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
from pathlib import Path, PurePosixPath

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


_SAFE_CONTAINER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _docker_container_running(container: str) -> bool:
    if not shutil.which("docker") or not _SAFE_CONTAINER_RE.match(str(container or "")):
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


def _set_env_var(env_text: str, key: str, value: str) -> str:
    safe_val = str(value).replace("\r", "").replace("\n", "")
    pattern = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
    line = f"{key}={safe_val}"
    if pattern.search(env_text):
        return pattern.sub(lambda _m: line, env_text, count=1)
    return env_text.rstrip() + "\n" + line + "\n"


def _prompt_llm_config(args: argparse.Namespace) -> tuple[str, str, str]:
    """Resolve (provider, base_url, model) interactively or from CLI flags."""
    provider = (getattr(args, "llm_provider", "") or "").strip().lower()
    base_url = (getattr(args, "llm_base_url", "") or "").strip()
    model = (getattr(args, "llm_model", "") or "").strip()
    if args.non_interactive or provider:
        return provider or "auto", base_url, model

    import reranker
    detected = reranker.discover_local_models()
    clis = reranker.detect_agent_clis()
    det_summary = ", ".join(f"{d['provider']} ({len(d['models'])} models)" for d in detected) or "none detected"
    cli_summary = ", ".join(clis) or "none detected"
    print(f"\n[AI Reranker] Local servers found: {det_summary} | Agent CLIs found: {cli_summary}")
    print("  1. auto   — Use local model if available, else API key / agent CLI, else host AI agent (Antigravity/Claude Code/Gemini/Cursor)")
    print("  2. local  — Choose a specific local server (Ollama, LM Studio, llama.cpp, Jan, or custom URL) & model")
    print("  3. openai / anthropic / gemini — Use a cloud API key & model")
    print("  4. agent  — Always use your host AI assistant / CLI (no local model needed)")
    print("  5. none   — Heuristic signals only (skip semantic reranking)")
    choice = input("Highlight reranker choice [1-5 / provider] (default: 1 auto): ").strip().lower()
    if choice in ("", "1", "auto"):
        return "auto", base_url, model
    if choice in ("4", "agent"):
        return "agent", "", ""
    if choice in ("5", "none", "off"):
        return "none", "", ""
    if choice in ("3", "openai", "anthropic", "gemini"):
        if choice == "3":
            sub_p = input("Cloud provider [openai/anthropic/gemini] (default: openai): ").strip().lower()
            provider = sub_p if sub_p in ("openai", "anthropic", "gemini") else "openai"
        else:
            provider = choice
        if not model:
            default_m = reranker.DEFAULT_CLOUD_MODELS.get(provider, "")
            model = input(f"Model name for {provider} (default: {default_m}): ").strip() or default_m
        if provider == "openai" and not base_url:
            base_url = input("Custom OpenAI-compatible base URL (blank for api.openai.com/v1, e.g. OpenRouter/Groq): ").strip()
        return provider, base_url, model

    # Local server selection
    if choice in ("2", "local"):
        if detected:
            print("Detected local servers:")
            for i, d in enumerate(detected, 1):
                print(f"  [{i}] {d['provider']} @ {d['base_url']} — models: {', '.join(d['models'][:6])}")
        lp = input("Local runtime [number / ollama / lmstudio / llamacpp / jan / local] (default: ollama): ").strip().lower()
        if lp.isdigit() and 1 <= int(lp) <= len(detected):
            picked = detected[int(lp) - 1]
            provider = picked["provider"]
            if not base_url:
                base_url = picked["base_url"]
        else:
            provider = lp if lp in ("ollama", "lmstudio", "llamacpp", "jan", "local", "vllm", "localai") else "ollama"
    else:
        provider = choice if choice in ("ollama", "lmstudio", "llamacpp", "jan", "local", "vllm", "localai") else "auto"

    if provider in reranker.LOCAL_PROVIDER_DEFAULTS or provider == "local":
        default_url = reranker.LOCAL_PROVIDER_DEFAULTS.get(provider, "http://127.0.0.1:1234/v1")
        if not base_url:
            base_url = input(f"Local server URL (default: {default_url}): ").strip() or default_url
        matching = next((d for d in detected if d["base_url"].rstrip("/") == base_url.rstrip("/")), None)
        if not model:
            if matching and matching["models"]:
                print(f"Available models at {base_url}: {', '.join(matching['models'])}")
                default_m = matching["models"][0]
                model = input(f"Which local model to use (default: {default_m}): ").strip() or default_m
            else:
                model = input("Which local model name to use (blank = auto-pick first available): ").strip()
    return provider, base_url, model


def cmd_init(args: argparse.Namespace) -> int:
    print(f"[init] Workspace: {BASE_DIR}")
    preset_name = args.preset
    if not args.non_interactive and not args.preset_explicit:
        ans = input("Choose niche preset [gaming/podcast] (default: gaming): ").strip().lower()
        if ans in ("gaming", "podcast"):
            preset_name = ans

    yt_privacy = (getattr(args, "youtube_privacy", "") or "").strip().lower()
    if not args.non_interactive and not yt_privacy:
        while yt_privacy not in ("public", "private"):
            try:
                ans_priv = input("YouTube upload visibility [private/public] (default: private for safe review; choose 'public' to publish immediately): ").strip().lower()
            except EOFError:
                ans_priv = ""
            if not ans_priv:
                yt_privacy = "private"
            elif ans_priv in ("public", "private"):
                yt_privacy = ans_priv
            else:
                print("Please enter 'public' or 'private'.")
    elif yt_privacy and yt_privacy not in ("public", "private"):
        raise ValueError(f"Invalid --youtube-privacy: {yt_privacy!r}")
    yt_privacy = yt_privacy or "private"

    req_perm = (getattr(args, "require_permission", "") or "").strip().lower()
    if not args.non_interactive and not req_perm:
        while req_perm not in ("true", "false"):
            try:
                ans_perm = input(
                    "Require explicit creator permission flag before publishing? [true/false] "
                    "(default: true to block clips without documented reuse permission): "
                ).strip().lower()
            except EOFError:
                ans_perm = ""
            if not ans_perm:
                req_perm = "true"
            elif ans_perm in ("true", "yes", "1", "y"):
                req_perm = "true"
            elif ans_perm in ("false", "no", "0", "n"):
                req_perm = "false"
            else:
                print("Please enter 'true' or 'false'.")
    elif req_perm and req_perm not in ("true", "yes", "1", "y", "false", "no", "0", "n"):
        raise ValueError(f"Invalid --require-permission: {req_perm!r}")
    req_perm = "false" if req_perm in ("false", "no", "0", "n") else "true"

    llm_provider, llm_base_url, llm_model = _prompt_llm_config(args)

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
        env_text = env_example.read_text(encoding="utf-8")
        env_text = _set_env_var(env_text, "CLIPFORGE_PRESET", preset_name)
        env_text = _set_env_var(env_text, "YOUTUBE_PRIVACY", yt_privacy)
        env_text = _set_env_var(env_text, "REQUIRE_PERMISSION_FLAG", req_perm)
        env_text = _set_env_var(env_text, "CLIPFORGE_LLM_PROVIDER", llm_provider)
        env_text = _set_env_var(env_text, "CLIPFORGE_LLM_BASE_URL", llm_base_url)
        env_text = _set_env_var(env_text, "CLIPFORGE_LLM_MODEL", llm_model)
        import tempfile as _tf
        fd, tmp_env = _tf.mkstemp(prefix=".env.", suffix=".tmp", dir=str(BASE_DIR))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(env_text)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_env, 0o600)
            os.replace(tmp_env, env_path)
        except BaseException:
            try:
                os.unlink(tmp_env)
            except OSError:
                pass
            raise
        print(f"[init] Created .env (0600, YOUTUBE_PRIVACY={yt_privacy}, REQUIRE_PERMISSION_FLAG={req_perm}, LLM={llm_provider}{':' + llm_model if llm_model else ''}) from .env.example — fill in your YouTube, IG, and Netlify values.")
    else:
        print("[init] Kept existing .env.")

    for fname in ("queue.json", "post_history.json"):
        p = BASE_DIR / fname
        if not p.exists():
            p.write_text("[]\n", encoding="utf-8")
            print(f"[init] Initialized empty {fname}.")

    # Render privacy templates from tracked privacy_site/ into gitignored build/privacy_site/
    # so repeated `init` runs cleanly re-substitute placeholders without dirtying source templates.
    tpl_dir = (BASE_DIR / "privacy_site") if (BASE_DIR / "privacy_site").exists() else (DATA_DIR / "privacy_site")
    out_site_dir = BASE_DIR / "build" / "privacy_site"
    if tpl_dir.exists():
        out_site_dir.mkdir(parents=True, exist_ok=True)
        import html as _html
        safe_brand = _html.escape(brand, quote=True)
        safe_email = _html.escape(email, quote=True)
        for html_f in tpl_dir.glob("*.html"):
            txt = html_f.read_text(encoding="utf-8")
            txt = txt.replace("{{BRAND_NAME}}", safe_brand).replace("{{CONTACT_EMAIL}}", safe_email)
            (out_site_dir / html_f.name).write_text(txt, encoding="utf-8")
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
   f. Optional: verify Studio -> Settings -> Upload defaults -> Visibility matches your preference (`YOUTUBE_PRIVACY` in `.env` controls API uploads directly).
   g. Run: clipforge auth --reauth

2) INSTAGRAM REELS + INSIGHTS (Free Meta Business System User)
   a. Make sure your Instagram is Professional (Creator/Business) and linked to a Facebook Page.
   b. Go to https://business.facebook.com/settings/system-users -> create a System User.
   c. Assign ONLY the specific Facebook Page + Meta App needed for this channel (avoid broad "Full Access" across unrelated portfolio assets):
      - Option A (Recommended isolation): assign strictly this 1 Page + 1 App.
      - Option B (Shared portfolio): assign multiple Pages/Apps only if managing multiple channels together.
   d. Click "Generate new token" — prefer an **expiring** token (e.g. 60 days) and rotate regularly.
      Grant only the permissions you need:
      - Posting + basic read: instagram_content_publish, instagram_basic, pages_show_list, pages_read_engagement
      - Optional insights/comments: instagram_manage_insights, instagram_manage_comments
      - Only add business_management if Meta requires it for your portfolio setup (avoid broad "Full Access" across unrelated assets).
      Revoke the System User token immediately in Meta Business Settings if .env is ever leaked.
      (WARNING: Instagram Reels have NO private/draft API — published Reels go live publicly immediately!)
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
    if host_ffmpeg and host_ff_ok:
        try:
            enc_out = subprocess.check_output([host_ffmpeg, "-hide_banner", "-encoders"], text=True, stderr=subprocess.DEVNULL, timeout=5)
            flt_out = subprocess.check_output([host_ffmpeg, "-hide_banner", "-filters"], text=True, stderr=subprocess.DEVNULL, timeout=5)
            has_x264 = "libx264" in enc_out
            has_ass = bool(re.search(r"\bass\s+V->V\b", flt_out))
            if not has_x264 or not has_ass:
                missing_ff = ", ".join(x for x, flag in (("libx264", has_x264), ("libass/ass filter", has_ass)) if not flag)
                print(f"Host ff codecs   : WARN — missing {missing_ff} (local captions/rendering need full ffmpeg build or Docker)")
            else:
                print("Host ff codecs   : OK (libx264 + libass)")
        except Exception:
            pass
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

    try:
        import reranker
        llm_prov = os.getenv("CLIPFORGE_LLM_PROVIDER", "auto").strip().lower()
        llm_url = os.getenv("CLIPFORGE_LLM_BASE_URL", "").strip()
        llm_model = os.getenv("CLIPFORGE_LLM_MODEL", "").strip()
        if llm_prov in ("none", "off", "disabled"):
            print("LLM reranker     : disabled (heuristics only)")
        elif llm_prov in ("openai", "anthropic", "gemini"):
            print(f"LLM reranker     : provider={llm_prov} model={llm_model or reranker.DEFAULT_CLOUD_MODELS.get(llm_prov, 'default')}")
        elif llm_prov == "agent":
            agent_clis = reranker.detect_agent_clis()
            print(f"LLM reranker     : provider=agent | agent CLIs={', '.join(agent_clis) or 'none (uses host AI agent handoff)'}")
        else:
            probe_url = llm_url if (llm_url and reranker._is_local_url(llm_url)) else ""
            local_srvs = reranker.discover_local_models(custom_base_url=probe_url)
            agent_clis = reranker.detect_agent_clis()
            if local_srvs:
                srv_desc = "; ".join(f"{s['provider']}@{s['base_url']} ({', '.join(s['models'][:3])})" for s in local_srvs)
                print(f"LLM reranker     : provider={llm_prov} model={llm_model or 'auto'} | local={srv_desc}")
            elif agent_clis:
                print(f"LLM reranker     : provider={llm_prov} | no local server; agent CLI fallback={', '.join(agent_clis)}")
            else:
                print(f"LLM reranker     : provider={llm_prov} | no local server or CLI; falls back to host AI agent handoff (Antigravity/Claude Code/Gemini/Cursor)")
    except Exception:
        pass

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
        return (PurePosixPath("/app/assets") / abs_p.relative_to(assets_dir)).as_posix()
    if abs_p == clips_dir or clips_dir in abs_p.parents:
        if mkdir_parent:
            abs_p.parent.mkdir(parents=True, exist_ok=True)
        return (PurePosixPath("/app/clips") / abs_p.relative_to(clips_dir)).as_posix()

    if abs_p.exists() and not mkdir_parent:
        import hashlib
        digest = hashlib.sha256(str(abs_p).encode("utf-8")).hexdigest()[:8]
        staged = f"/app/assets/_staged_{digest}_{abs_p.name}"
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
    path_flags = ("--src", "--subs-json", "--voiceover-audio", "--crop-profiles-file", "--fonts-dir")
    while i < len(extra_args):
        tok = extra_args[i]
        if "=" in tok and tok.startswith("--"):
            eq_k, eq_v = tok.split("=", 1)
            if eq_k in path_flags:
                mapped.extend([eq_k, _map_container_path(eq_v, container, mkdir_parent=False)])
                i += 1
                continue
            if eq_k in ("--out", "--thumb-out", "--verify-dir"):
                if eq_k == "--out":
                    out_requested = Path(eq_v)
                elif eq_k == "--thumb-out":
                    thumb_requested = Path(eq_v)
                else:
                    has_verify_dir = True
                mapped.extend([eq_k, _map_container_path(eq_v, container, mkdir_parent=True)])
                i += 1
                continue
        val = extra_args[i + 1] if i + 1 < len(extra_args) else None
        if tok in path_flags and val is not None:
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

    docker_env_args: list[str] = []
    for _ek in (
        "CLIPFORGE_FFMPEG_THREADS", "CLIPFORGE_FULL_BLEED", "CLIPFORGE_SMART_REFRAME",
        "CLIPFORGE_X264_PRESET", "CLIPFORGE_MEDIA_QA", "CLIPFORGE_REFRAME_TIMEOUT",
        "CLIPFORGE_FONTS_DIR", "CLIPFORGE_YUNET_MODEL",
    ):
        _ev = os.getenv(_ek, "").strip()
        if _ev:
            docker_env_args.extend(["-e", f"{_ek}={_ev}"])

    verify_requested: Path | None = None
    for i_orig, tok_orig in enumerate(extra_args):
        if tok_orig == "--verify-dir" and i_orig + 1 < len(extra_args):
            verify_requested = Path(extra_args[i_orig + 1])
        elif tok_orig.startswith("--verify-dir="):
            verify_requested = Path(tok_orig.split("=", 1)[1])

    proc = subprocess.run(["docker", "exec", *docker_env_args, container, "python3", "/app/render_clip.py", *mapped])
    clips_dir = (BASE_DIR / "clips").resolve()
    if proc.returncode == 0:
        for req_path in (out_requested, thumb_requested):
            if req_path is None:
                continue
            abs_out = (BASE_DIR / req_path).resolve() if not req_path.is_absolute() else req_path.resolve()
            if clips_dir not in abs_out.parents:
                abs_out.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["docker", "cp", f"{container}:/app/clips/{abs_out.name}", str(abs_out)], check=True)
        if verify_requested is not None:
            abs_v = (BASE_DIR / verify_requested).resolve() if not verify_requested.is_absolute() else verify_requested.resolve()
            if clips_dir not in abs_v.parents:
                abs_v.mkdir(parents=True, exist_ok=True)
                subprocess.run(["docker", "cp", f"{container}:/app/clips/{abs_v.name}/.", str(abs_v)], check=True)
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

    import autopost as _ap
    queue_path = BASE_DIR / "queue.json"
    with _ap.acquire_publish_lock(queue_path.parent / ".publish.lock"):
        items = json.loads(queue_path.read_text(encoding="utf-8")) if queue_path.exists() else []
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
        if getattr(args, "permission_verified", False):
            entry["permission_verified"] = True
            entry["sourcing_type"] = "creator_approved"
        if getattr(args, "granted_by", "") or getattr(args, "reference_url", "") or getattr(args, "expires_at", ""):
            ev = {}
            if args.granted_by:
                ev["granted_by"] = args.granted_by.strip()
            if args.reference_url:
                ev["reference_url"] = args.reference_url.strip()
            if args.expires_at:
                ev["expires_at"] = args.expires_at.strip()
            entry["permission_evidence"] = ev

        if getattr(args, "made_for_kids", None) is not None:
            entry["made_for_kids"] = args.made_for_kids == "true"

        items.append(entry)
        _ap._atomic_write_json(queue_path, items)
    print(f"[queue-add] Added '{args.id}' to {queue_path.name} (platforms={target_platforms}, scheduled={args.scheduled_date or 'immediate'}).")
    return 0


def cmd_queue_list() -> int:
    queue_path = BASE_DIR / "queue.json"
    if not queue_path.exists():
        print("queue.json does not exist yet (run `python clipforge.py init`).")
        return 0
    items = json.loads(queue_path.read_text(encoding="utf-8"))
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
    p_init.add_argument("--require-permission", choices=["true", "false"], default="", help="Set REQUIRE_PERMISSION_FLAG in .env (true or false)")
    p_init.add_argument(
        "--llm-provider",
        choices=["auto", "ollama", "lmstudio", "llamacpp", "jan", "local", "vllm", "localai", "openai", "anthropic", "gemini", "agent", "none"],
        default="",
        help="Semantic reranker backend (default: auto with local->API->CLI->host agent fallback)",
    )
    p_init.add_argument("--llm-base-url", default="", help="Optional custom endpoint for local/OpenAI-compatible model server")
    p_init.add_argument("--llm-model", default="", help="Optional model name (local model tag or cloud model ID)")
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
    p_app.add_argument("--granted-by", default="", help="Who granted reuse permission")
    p_app.add_argument("--reference-url", default="", help="URL to written permission / license / clipping policy")
    p_app.add_argument("--scope", default="", help="Permitted scope (e.g. shorts_reels)")
    p_app.add_argument("--platforms", default="", help="Comma-separated platforms covered (e.g. youtube,instagram)")
    p_app.add_argument("--expires-at", default="", help="Optional ISO expiry date (e.g. 2027-06-30)")
    p_app.add_argument("--notes", default="", help="Additional permission notes")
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
    p_qa.add_argument("--made-for-kids", choices=["true", "false"], default=None, help="Explicit YouTube Made-for-Kids classification for this clip")
    p_qa.add_argument("--permission-verified", action="store_true", help="Explicitly assert you have reuse permission for this clip")
    p_qa.add_argument("--granted-by", default="", help="Who granted reuse permission")
    p_qa.add_argument("--reference-url", default="", help="URL to permission/license evidence")
    p_qa.add_argument("--expires-at", default="", help="Optional ISO permission expiry date")

    sub.add_parser("queue-list", help="Show items and status in queue.json")
    sub.add_parser("dashboard", aliases=["ui"], add_help=False, help="Open local web dashboard to view clips, QA frames, queue & stats")
    sub.add_parser("stats", help="Print live YouTube Analytics + Instagram Insights performance JSON")
    sub.add_parser("publish", add_help=False, help="Publish next pending queue.json item to YouTube Shorts & Instagram Reels")

    args, unknown = parser.parse_known_args()
    passthrough_cmds = {"auth", "scout", "discover", "pipeline", "render", "dashboard", "ui", "stats", "publish"}
    if args.command and args.command not in passthrough_cmds and unknown:
        print(f"ERROR: Unrecognized argument(s) for '{args.command}': {' '.join(unknown)}", file=sys.stderr)
        return 2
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
            wiz = argparse.Namespace(preset="gaming", preset_explicit=False, youtube_privacy="", require_permission="", llm_provider="", llm_base_url="", llm_model="", brand="", email="", non_interactive=False, force=False)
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
        ev = {
            k: v.strip()
            for k, v in (
                ("granted_by", args.granted_by),
                ("reference_url", args.reference_url),
                ("scope", args.scope),
                ("platforms", args.platforms),
                ("expires_at", args.expires_at),
                ("notes", args.notes),
            )
            if str(v or "").strip()
        }
        ok = discovery.approve_creator(BASE_DIR, args.creator, status=args.status, evidence=ev or None)
        print(f"Creator '{args.creator}' -> {args.status}" + (f" (evidence keys: {sorted(ev)})" if ev else "") if ok else f"Creator '{args.creator}' not found in creators_db.json")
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
