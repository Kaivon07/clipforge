# ClipForge

**Open-source, agent-native short-form clipping, 60fps FFmpeg rendering, stats-first retention learning, and `$0/month` YouTube Shorts + Instagram Reels auto-publisher.**

Built for creators, editors, and AI coding agents in the clipping industry who want full control over sourcing, rendering quality, analytics feedback, and zero monthly SaaS fees.

---

## Why ClipForge?

- **Official-Source-Only Scouting (`scout_trends.py`)** — Separates trend discovery from video sourcing so clips are cut strictly from verified creator, streamer, or podcast official channels (`/videos`, `/streams`, Twitch VODs) via fast `<= 90s` `yt-dlp --download-sections`.
- **Smooth 1080x1920 30/60fps Single-Pass Renderer (`render_clip.py`)** — Targets 60fps CFR for high-fps (`>=48fps`) sources and 30fps CFR for lower-fps sources, aligns lip-sync with post-input seek + PTS reset, burns dynamic active-word yellow captions directly from free `.json3` subtitles (`0 MB` Whisper/GPU overhead), supports `split_cam` (configurable `--cam-height`) & full-bleed/smart `blur_card`, and emits a 9-frame `3x3` QA contact sheet + automated media QA per render.
- **Stats-First Learn & Adapt Loop (`--stats`)** — Pulls **YouTube Data + YouTube Analytics v2** (`averageViewPercentage`, `averageViewDuration`, `estimatedMinutesWatched`, `subscribersGained`, `shares`) and **Instagram Insights** (`views`, `reach`, `saved`, `shares`, `total_interactions`), groups results by duration bucket and framing mode, and builds an `adaptation_playbook` before you pick the next clip.
- **`$0/month` Direct Publishing (`autopost.py`)** — Direct YouTube Data API v3 uploads + Instagram Graph API Reels publishing using **0-credit Netlify draft deploy previews** for temporary HTTPS media staging, with per-platform idempotency and duplicate segment blocking.
- **Universal AI Highlight Reranking (`reranker.py`)** — Works with **any** local model server (**Ollama**, **LM Studio**, **llama.cpp**, **Jan**, **vLLM**, or custom OpenAI-compatible URL), cloud APIs (**OpenAI**, **Anthropic**, **Google Gemini**), or falls back to your active host AI assistant (**Antigravity**, **Claude Code**, **Gemini CLI**, **Codex**, **Cursor**) via CLI auto-detection or a structured `needs_agent_rerank` handoff instead of silently skipping reranking.
- **Preset-Driven + Docker or Local** — Ships with ready-to-use `gaming` and `podcast` presets (`presets/`), works natively with local `ffmpeg`/`yt-dlp` or via the included `clipforge-worker` Docker container, and includes an installable AI Agent Skill (`skills/clipforge/`).

---

## Zero-Coding 1-Prompt AI Setup (Fastest Way)

Don't want to touch code or config files yourself? Open **Antigravity**, **Claude Code**, **Cursor**, or **Codex** and paste:

> **"Install https://github.com/Kaivon07/clipforge and guide me step-by-step through setting it up."**

ClipForge includes root AI onboarding guides ([`AGENTS.md`](AGENTS.md), [`CLAUDE.md`](CLAUDE.md)) and an installable skill (`skills/clipforge/`), so your AI assistant will automatically run the installer, ask a few plain-English questions, create your config/privacy pages, and walk you click-by-click through connecting YouTube, Instagram, and Netlify.

---

## Important Safety & Rights Defaults

- **Reuse permission required by default (`REQUIRE_PERMISSION_FLAG=true`):** Official-channel status confirms *source identity*, **not** permission to republish. Record explicit reuse evidence (`approve-creator` / `queue-add` / Dashboard) or use your own footage.
- **YouTube `private` vs Instagram `public`:** `YOUTUBE_PRIVACY=private` is the default, **but Instagram Reels has no private/draft API** — publishing to `instagram` immediately posts publicly.
- **Local-only LLM privacy by default (`CLIPFORGE_LLM_PRIVACY=local_only`):** Cloud LLM calls are blocked unless you explicitly opt into `cloud_text` or `cloud_multimodal`.
- **Human review recommended:** Treat highlight/rerank scores as editorial candidate rankings, not calibrated viral probabilities. Inspect `*_sheet.jpg` and verify rights before publishing publicly.

---

## Quickstart (Manual Terminal)

### 1. One-Command Bootstrap

**Requirements:** Python 3.10+, **FFmpeg >= 5.1** (`-fps_mode`), and **yt-dlp[default] + Deno** (or Docker Desktop).

```bash
git clone https://github.com/Kaivon07/clipforge.git
cd clipforge
./install.sh
```

Or install manually (macOS / Linux / WSL / Windows):

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e .
docker compose up -d             # optional: runs FFmpeg + Deno + yt-dlp in Docker
```

### 2. Guided Setup Wizard & Health Check

```bash
clipforge init                   # interactive wizard (or simply run: clipforge)
clipforge guide                  # plain-English click-by-click API setup walkthrough
clipforge doctor
```

`init` creates:
- `.env` from `.env.example`
- `creators.json` from your chosen preset (add or edit your own channels anytime)
- Empty `queue.json` and `post_history.json`
- Personalized `build/privacy_site/` compliance pages for Google Cloud & Netlify (rendered from untouched `privacy_site/` templates)

### 3. Connect YouTube, Instagram & Netlify ($0/mo)

Follow [skills/clipforge/references/setup-apis.md](skills/clipforge/references/setup-apis.md), save `secrets/client_secret.json`, fill `.env`, then authorize YouTube (including Analytics read-only):

```bash
python clipforge.py auth --reauth
python clipforge.py publish --live-check
```

---

## Core CLI Commands

| Command | Description |
| :--- | :--- |
| `clipforge init` | Interactive wizard for `.env`, preset (`gaming` / `podcast`), and `build/privacy_site/` |
| `clipforge guide` | Plain-English setup walkthrough for YouTube, Instagram & Netlify |
| `clipforge doctor` | Checks Python deps, `ffmpeg`/`ffprobe`, Deno, `yt-dlp`, Docker worker, and credentials |
| `clipforge dashboard` | Opens local web UI (`127.0.0.1:8765`) to play clips, inspect QA frames, queue & view stats |
| `clipforge auth [--reauth]` | Authorizes YouTube Data + Analytics (`yt-analytics.readonly`) OAuth 2.0 |
| `python clipforge.py stats` | Pulls live YouTube Analytics + Instagram Insights + `adaptation_playbook` |
| `python clipforge.py scout` | Pulls live stats + rotated official creator feeds + discovery signals |
| `python clipforge.py scout --transcript-peaks <url>` | Multi-signal scoring (0-3.5s hook, payoff escalation, WPM, pause boundaries) |
| `python clipforge.py scout --audio-peaks <file>` | FFmpeg RMS loudness spike scoring for reaction/climax moments |
| `python clipforge.py scout --verify-channels` | Verifies preset `channel_id` values against live YouTube channels |
| `python clipforge.py render ...` | Renders 1080x1920 30/60fps CFR clip + ASS captions + 9-frame contact sheet & media QA (local or Docker) |
| `python clipforge.py queue-add ...` | Validates required fields/MP4 and appends an item to `queue.json` |
| `python clipforge.py queue-list` | Lists queued items, status, and validation errors |
| `python clipforge.py publish [--dry-run]` | Uploads next valid due `queue.json` item to YouTube Shorts & Instagram Reels |

### Render Example (`split_cam` for stream facecam or 2-speaker podcast)

```bash
python clipforge.py render \
  --src assets/sample_section.mp4 \
  --start 4.0 \
  --dur 22.0 \
  --mode split_cam \
  --cam-height 760 \
  --cam-crop "crop=420:320:0:0" \
  --crop "crop=iw*0.85:ih*0.92:iw*0.075:ih*0.04" \
  --hook1 "HE DID NOT EXPECT THIS" \
  --subs-json assets/sample_section.en.json3 \
  --subs-offset 120.0 \
  --out clips/clip_001.mp4
```

---

## Use with AI Coding Agents (HyperFrames-Style Skill)

ClipForge ships with an agent skill in [`skills/clipforge/SKILL.md`](skills/clipforge/SKILL.md). Users of Claude Code, Cursor, Codex, or Antigravity can install it directly once published to GitHub:

```bash
npx skills add Kaivon07/clipforge
```

---

## Repository Structure

```text
clipforge/
├── clipforge.py              # Unified CLI (init, doctor, auth, scout, render, stats, publish)
├── auth_youtube.py           # YouTube Data + Analytics OAuth 2.0 setup
├── scout_trends.py           # Preset-driven official feed scout & analytics adaptation engine
├── render_clip.py            # Low-RAM 1080x1920 60fps CFR FFmpeg + word-caption renderer
├── autopost.py               # YouTube Shorts + Instagram Reels publisher w/ 0-credit Netlify staging
├── presets/                  # Starter gaming.json & podcast.json creator/metric configurations
├── privacy_site/             # Static homepage, Privacy Policy & Terms templates for API compliance
├── skills/clipforge/         # Agent-native skill + API setup guide
├── Dockerfile                # Self-contained FFmpeg + yt-dlp + open fonts worker image
├── docker-compose.yml        # Spins up clipforge-worker cleanly
└── .env.example              # Safe environment variable template
```

---

## License

GNU Affero General Public License v3.0 (`AGPL-3.0-only`) — see [LICENSE](LICENSE).

Anyone modifying or running a modified version of ClipForge as a network service (including a SaaS or hosted product) must make the corresponding source code available under AGPL-3.0. Earlier commits published prior to this change remain under their original MIT license.
