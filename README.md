# ClipForge

**Open-source, agent-native short-form clipping, 60fps FFmpeg rendering, stats-first retention learning, and `$0/month` YouTube Shorts + Instagram Reels auto-publisher.**

Built for creators, editors, and AI coding agents in the clipping industry who want full control over sourcing, rendering quality, analytics feedback, and zero monthly SaaS fees.

---

## Why ClipForge?

- **Official-Source-Only Scouting (`scout_trends.py`)** — Separates trend discovery from video sourcing so clips are cut strictly from verified creator, streamer, or podcast official channels (`/videos`, `/streams`, Twitch VODs) via fast `<= 90s` `yt-dlp --download-sections`.
- **Smooth 1080x1920 60fps Single-Pass Renderer (`render_clip.py`)** — Preserves native frame rates up to 60fps CFR, aligns lip-sync with post-input seek + PTS reset, burns dynamic active-word yellow captions directly from free `.en.json3` subtitles (`0 MB` Whisper/GPU overhead), supports `split_cam` (configurable `--cam-height`) & `blur_card`, and emits 3 QA frames per render.
- **Stats-First Learn & Adapt Loop (`--stats`)** — Pulls **YouTube Data + YouTube Analytics v2** (`averageViewPercentage`, `averageViewDuration`, `estimatedMinutesWatched`, `subscribersGained`, `shares`) and **Instagram Insights** (`views`, `reach`, `saved`, `shares`, `total_interactions`), groups results by duration bucket and framing mode, and builds an `adaptation_playbook` before you pick the next clip.
- **`$0/month` Direct Publishing (`autopost.py`)** — Direct YouTube Data API v3 uploads + Instagram Graph API Reels publishing using **0-credit Netlify draft deploy previews** for temporary HTTPS media staging, with per-platform idempotency and duplicate segment blocking.
- **Preset-Driven + Docker or Local** — Ships with ready-to-use `gaming` and `podcast` presets (`presets/`), works natively with local `ffmpeg`/`yt-dlp` or via the included `clipforge-worker` Docker container, and includes an installable AI Agent Skill (`skills/clipforge/`).

---

## Quickstart

### 1. Install dependencies

**Requirements:** Python 3.10+, **FFmpeg >= 5.1** (needed for `-fps_mode`), and **yt-dlp[default] + Deno** (or use the bundled Docker worker).

```bash
git clone https://github.com/Kaivon07/clipforge.git
cd clipforge
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Install `ffmpeg`, `yt-dlp`, and `deno` locally (e.g. `brew install ffmpeg yt-dlp deno` on macOS), **or** spin up the bundled Docker worker (`clipforge render`, `scout`, and `doctor` use it automatically when host `ffmpeg` isn't present):

```bash
docker compose up -d
```

### 2. Initialize your project & run `doctor`

```bash
python clipforge.py init --preset gaming   # or --preset podcast
python clipforge.py doctor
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
| `python clipforge.py init` | Interactive wizard for `.env`, preset (`gaming` / `podcast`), and `privacy_site/` |
| `python clipforge.py doctor` | Checks Python deps, `ffmpeg`/`ffprobe`, `yt-dlp`, Docker worker, and credentials |
| `python clipforge.py auth [--reauth]` | Authorizes YouTube Data + Analytics (`yt-analytics.readonly`) OAuth 2.0 |
| `python clipforge.py stats` | Pulls live YouTube Analytics + Instagram Insights + `adaptation_playbook` |
| `python clipforge.py scout` | Pulls live stats + rotated official creator feeds + discovery signals |
| `python clipforge.py scout --transcript-peaks <url>` | Multi-signal scoring (0-3.5s hook, payoff escalation, WPM, pause boundaries) |
| `python clipforge.py scout --audio-peaks <file>` | FFmpeg RMS loudness spike scoring for reaction/climax moments |
| `python clipforge.py scout --verify-channels` | Verifies preset `channel_id` values against live YouTube channels |
| `python clipforge.py render ...` | Renders 1080x1920 60fps CFR clip + ASS captions + 3 QA frames (local or Docker) |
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

MIT — see [LICENSE](LICENSE).
