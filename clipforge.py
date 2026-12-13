#!/usr/bin/env python3
"""
ClipForge Unified CLI — Open-source short-form clipping, rendering & $0/mo auto-publishing.

Commands:
  python clipforge.py init [--preset gaming|podcast]
  python clipforge.py doctor
  python clipforge.py auth [--reauth]
  python clipforge.py scout [flags...]
  python clipforge.py render [flags...]
  python clipforge.py stats
  python clipforge.py publish [flags...]
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


def _run_module(script_name: str, extra_args: list[str]) -> int:
    proc = subprocess.run([sys.executable, str(BASE_DIR / script_name), *extra_args])
    return proc.returncode


def cmd_init(args: argparse.Namespace) -> int:
    preset_name = args.preset
    if not args.non_interactive and not args.preset_explicit:
        ans = input("Choose niche preset [gaming/podcast] (default: gaming): ").strip().lower()
        if ans in ("gaming", "podcast"):
            preset_name = ans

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

    preset_path = BASE_DIR / "presets" / f"{preset_name}.json"
    if not preset_path.exists():
        print(f"ERROR: Preset not found: {preset_path}")
        return 1

    creators_path = BASE_DIR / "creators.json"
    if not creators_path.exists() or args.force:
        shutil.copyfile(preset_path, creators_path)
        print(f"[init] Wrote {creators_path.name} from preset '{preset_name}'.")
    else:
        print(f"[init] Kept existing {creators_path.name} (pass --force to overwrite).")

    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        env_text = (BASE_DIR / ".env.example").read_text()
        env_text = env_text.replace("CLIPFORGE_PRESET=gaming", f"CLIPFORGE_PRESET={preset_name}", 1)
        env_path.write_text(env_text)
        print("[init] Created .env from .env.example — fill in your YouTube, IG, and Netlify values.")
    else:
        print("[init] Kept existing .env.")

    for fname in ("queue.json", "post_history.json"):
        p = BASE_DIR / fname
        if not p.exists():
            p.write_text("[]\n")
            print(f"[init] Initialized empty {fname}.")

    site_dir = BASE_DIR / "privacy_site"
    if site_dir.exists() and (brand != "MyClipChannel" or email != "contact@example.com"):
        for html in site_dir.glob("*.html"):
            txt = html.read_text()
            txt = txt.replace("{{BRAND_NAME}}", brand).replace("{{CONTACT_EMAIL}}", email)
            html.write_text(txt)
        print(f"[init] Personalized privacy_site/ templates for '{brand}' ({email}).")

    print("\nNext steps:")
    print("  1. Save Google OAuth Desktop client JSON to secrets/client_secret.json")
    print("  2. Fill IG_USER_ID, IG_ACCESS_TOKEN, NETLIFY_* in .env")
    print("  3. Run: python clipforge.py doctor")
    print("  4. Run: python clipforge.py auth --reauth")
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    load_dotenv(BASE_DIR / ".env", override=True)
    ok = True
    print("=== ClipForge Doctor ===")
    print(f"Python           : {sys.version.split()[0]} ({sys.executable})")

    for tool in ("ffmpeg", "ffprobe", "yt-dlp", "docker"):
        path = shutil.which(tool)
        status = f"OK ({path})" if path else ("OPTIONAL/MISSING" if tool == "docker" else "MISSING (install locally or use Docker worker)")
        print(f"{tool:<16} : {status}")
        if tool in ("ffmpeg", "ffprobe") and not path:
            # Fine only if Docker worker is running
            pass

    container = os.getenv("CLIPFORGE_DOCKER_CONTAINER", "clipforge-worker").strip() or "clipforge-worker"
    docker_running = False
    if shutil.which("docker"):
        try:
            out = subprocess.check_output(
                ["docker", "inspect", "-f", "{{.State.Running}}", container],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=4,
            ).strip()
            docker_running = out == "true"
        except Exception:
            docker_running = False
    print(f"Docker worker    : {'RUNNING (' + container + ')' if docker_running else 'NOT RUNNING (local mode will be used if ffmpeg+yt-dlp are on host)'}")

    if not docker_running and not (shutil.which("ffmpeg") and shutil.which("ffprobe") and shutil.which("yt-dlp")):
        ok = False
        print("Media engine     : NEEDS ATTENTION — either install ffmpeg+yt-dlp locally OR run `docker compose up -d`")
    else:
        print("Media engine     : OK")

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


def main() -> int:
    parser = argparse.ArgumentParser(description="ClipForge CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize .env, creators.json preset, queue/history, and privacy_site templates")
    p_init.add_argument("--preset", choices=["gaming", "podcast"], default="gaming")
    p_init.add_argument("--brand", default="")
    p_init.add_argument("--email", default="")
    p_init.add_argument("--non-interactive", action="store_true")
    p_init.add_argument("--force", action="store_true")

    sub.add_parser("doctor", help="Check local dependencies, worker container, and API credentials")
    sub.add_parser("auth", add_help=False, help="Run YouTube Data + Analytics OAuth flow")
    sub.add_parser("scout", add_help=False, help="Run official-source trend scout + stats adaptation")
    sub.add_parser("render", add_help=False, help="Render 1080x1920 60fps vertical Short/Reel with dynamic word captions")
    sub.add_parser("stats", help="Print live YouTube Analytics + Instagram Insights performance JSON")
    sub.add_parser("publish", add_help=False, help="Publish next pending queue.json item to YouTube Shorts & Instagram Reels")

    args, unknown = parser.parse_known_args()
    if args.command == "init":
        args.preset_explicit = "--preset" in sys.argv
        return cmd_init(args)
    if args.command == "doctor":
        return cmd_doctor(args)
    if args.command == "auth":
        return _run_module("auth_youtube.py", unknown)
    if args.command == "scout":
        return _run_module("scout_trends.py", unknown)
    if args.command == "render":
        return _run_module("render_clip.py", unknown)
    if args.command == "stats":
        return _run_module("autopost.py", ["--stats", *unknown])
    if args.command == "publish":
        return _run_module("autopost.py", unknown)
    return 1


if __name__ == "__main__":
    sys.exit(main())
