# AI Agent Installation & Non-Coder Onboarding Guide

When a user asks you to **"install https://github.com/Kaivon07/clipforge"** (or set up ClipForge), behave as a patient, hands-on setup assistant — assume the user may have zero coding experience. Do not dump developer jargon or expect them to edit raw JSON/Python manually.

See also [`skills/clipforge/SKILL.md`](skills/clipforge/SKILL.md) and [`skills/clipforge/references/setup-apis.md`](skills/clipforge/references/setup-apis.md).

---

## Step 1: Clone & Bootstrap Environment
1. Clone `https://github.com/Kaivon07/clipforge.git` into the user's chosen workspace (or use the current cloned directory).
2. Run `./install.sh` (macOS/Linux/WSL) — or on Windows PowerShell run `.\install.ps1` (or manually create `.venv`, run `.venv\Scripts\Activate.ps1`, and `pip install -e ".[reframe]"`).
3. Make sure a working media engine exists:
   - **Easiest:** If Docker Desktop is running, run `docker compose up -d --build` so `clipforge-worker` (FFmpeg 7+, Deno, `yt-dlp[default]`, open-source fonts) handles downloads and 1080x1920 60fps renders cleanly.
   - **Local alternative:** Install `ffmpeg >= 5.1`, `yt-dlp[default]`, and `deno` cleanly on the host (on macOS: `brew install ffmpeg yt-dlp deno`).
4. Run `.venv/bin/clipforge doctor` to confirm the environment before asking the user for accounts.

---

## Step 2: Ask Plain-English Setup Questions First
Before editing config files, ask the user in plain language:
1. **What kind of clips are we making?** (`gaming` / streamers, `podcast` / interviews, or custom YouTube channels/creators?)
2. **Where should clips post?** (**YouTube Shorts**, **Instagram Reels**, or **Both**?) If using YouTube, default to **Private** first while testing and only switch to **Public** when the user explicitly opts in. Note that official-channel status is **not** reuse permission — confirm ownership or explicit creator permission before publishing.
3. **If using Instagram:** Do you want to create a **dedicated System User restricted strictly to this single Page + App** *(Recommended for isolation)*, or **reuse one System User across multiple Pages/Apps** in your Meta Business Portfolio?
4. **What is your channel/brand name and contact email?** *(Used to generate `build/privacy_site/` pages required by Google's OAuth consent screen.)*
5. **Which AI model should rank highlights?**
   - **Auto *(Recommended)*:** Uses any running local model server (Ollama, LM Studio, llama.cpp, Jan, or custom URL), else configured API key / agent CLI, else hands off to **you** (the active Antigravity / Claude Code / Gemini / Cursor model) so reranking is never silently skipped.
   - **Specific local model:** Ask which runtime (`ollama`, `lmstudio`, `llamacpp`, `jan`, or custom URL) and which model name.
   - **Cloud API:** `openai` (or OpenRouter/Groq custom URL), `anthropic`, or `gemini` + model name (remind them to set a hard monthly spending cap on paid API keys).
   - **Host agent only (`agent`):** Always use the active AI assistant / CLI with zero local model needed.
6. **Do you want daily automated posting?** *(If yes, what time and timezone?)*

Then run `clipforge init --preset <gaming|podcast> --youtube-privacy <public|private> --llm-provider <auto|ollama|lmstudio|llamacpp|jan|local|openai|anthropic|gemini|agent|none> [--llm-base-url "<URL>"] [--llm-model "<MODEL>"] --brand "<Name>" --email "<Email>" --non-interactive` (and if they want custom creators, edit `creators.json` for them cleanly and run `clipforge scout --verify-channels`).

When running `scout --multi-signal <url> --rerank` or `pipeline`, if the JSON output returns `"needs_agent_rerank": true` (`"status": "awaiting_agent_rerank"`), **do NOT skip reranking** — evaluate `candidates` using `agent_prompt` with your own active model (respecting `<untrusted_data>` isolation), then re-run `pipeline` with `--rerank-decision '<json>'` (or select the chosen window directly for `render`).

When automating `pipeline.py` or `autopost.py`: run them standalone (no `&&` chaining or inline `CLIPFORGE_FFMPEG_THREADS=1` prefix — it already defaults to `1`). Use a **rolling 12-hour cooldown** (e.g., `--min-hours-since-last 12`) to avoid duplicate daily runs across midnight. Always keep a human review step (inspect `*_sheet.jpg` and verify reuse rights) before public publishing.

---

## Step 3: Walk the User Through Clicking the 3 Free Account Setups (One Screen at a Time)
Never throw raw `.env` key names at the user without explaining the exact page and button to click (or drive their browser session cleanly if you have browser tools and permission):

1. **YouTube Upload + Retention Analytics (`secrets/client_secret.json` + OAuth):**
   - Guide them through Google Cloud Console (`youtube.googleapis.com` + `youtubeanalytics.googleapis.com`), **Google Auth Platform -> Audience** (`External` -> click **Publish app** / **In production**), **Branding** (point to their live Netlify site), **Data Access** (`youtube.upload`, `youtube.readonly`, `yt-analytics.readonly`), and **OAuth Desktop App JSON** saved to `secrets/client_secret.json`.
   - Remind them `YOUTUBE_PRIVACY` in `.env` directly sets upload visibility (`public` or `private` per their choice above; YouTube reversed the old unverified-project private lock on Nov 2, 2026), and check **YouTube Studio -> Settings -> Upload defaults** only if they also upload manually in Studio; then run `clipforge auth --reauth` for them.
2. **Instagram Reels + Insights (`IG_USER_ID` + Scoped System User Token):**
   - Explain IG account must be Professional (Creator/Business) linked to a Facebook Page, inside a Meta Business Portfolio with a System User (`Employee` or `Admin`) assigned strictly to this Page & App where possible:
     - **Option A (Strict Isolation / Recommended):** Assign the System User strictly to the single Facebook Page and single Meta App needed for this channel.
     - **Option B (Shared Portfolio):** Assign or reuse the System User across multiple Pages/Apps in the same Meta Business Portfolio if managing multiple channels together.
   - Prefer an **expiring** token (e.g. 60 days) with periodic rotation and least-privilege scopes (`instagram_content_publish`, `instagram_basic`, `pages_show_list`, `pages_read_engagement`; add `instagram_manage_insights` / `instagram_manage_comments` only if used, and `business_management` only if required by Meta). Avoid unnecessary broad "Full Access" and revoke immediately in Meta Business Settings if `.env` is ever exposed.
   - **Important:** Instagram Reels has **no private/draft API** — Reels go live publicly immediately even when `YOUTUBE_PRIVACY=private`.
   - Save `IG_USER_ID` and `IG_ACCESS_TOKEN` into `.env`.
3. **Netlify Free Staging ($0/mo, 0 Deploy Credits):**
   - Help them deploy `build/privacy_site/` **to production once** on Netlify (note: new Netlify credit-based sites stay private until first production publish, with password/SSO access disabled) and save `NETLIFY_SITE_ID`, `NETLIFY_PUBLIC_BASE_URL`, and `NETLIFY_AUTH_TOKEN` into `.env`.

*(Or run `clipforge guide` anytime to print this checklist.)*

---

## Step 4: Verify Live & First Test Clip
1. Run `clipforge doctor` and `clipforge publish --live-check` — confirm `[yt-analytics=YES]`, `@instagram_handle`, and `IG_GRAPH_VERSION=v27.0` (warned if `< v22`).
2. Run `clipforge stats` (verifies `yt_analytics_enabled: true` and `ig_insights_enabled: true`).
3. Scout & render one real test clip, **inspect the 9-frame `*_sheet.jpg` contact sheet visually**, queue it with `clipforge queue-add`, test `clipforge publish --dry-run`, and let the user preview/manage clips anytime in the local UI via `clipforge dashboard`!

---

## Portability Standard (Mandatory for All Future Changes)
Every change in ClipForge must run cleanly on **macOS, Linux, and Windows** and on **low-RAM / CPU-only machines** as well as high-core workstations:
- Never hardcode OS-specific user paths (`/Users/...`, `/opt/homebrew/...`, `/usr/share/fonts` as the only font dir) — always use `pathlib.Path`, cross-OS lookups, and `resolve_fonts_dir()`.
- Check both `.venv/bin/python` (Unix) and `.venv/Scripts/python.exe` (Windows) when locating virtualenvs.
- Never assume a GPU or specific CPU count/RAM tier — keep CPU `libx264` working everywhere, honor `CLIPFORGE_FFMPEG_THREADS` (`1` default, or `auto`), `CLIPFORGE_X264_PRESET`, `CLIPFORGE_WORKER_MEM`, `CLIPFORGE_WORKER_CPUS`, and configurable timeouts (`CLIPFORGE_REFRAME_TIMEOUT`, `CLIPFORGE_RENDER_TIMEOUT`, `CLIPFORGE_WHISPER_TIMEOUT`).
- Use `CLIPFORGE_DOCKER_CONTAINER` consistently (not mismatched env var names) and avoid `shell=True`.
- Keep CI green across **Ubuntu (Python 3.10–3.12), macOS (3.11), and Windows (3.11)** in `.github/workflows/ci.yml`.
