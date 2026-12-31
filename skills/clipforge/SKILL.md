---
name: clipforge
description: >-
  Open-source workflow and agent playbook for vertical short-form clipping
  (gaming streams, podcasts, interviews), low-RAM 1080x1920 60fps FFmpeg rendering,
  stats-first retention adaptation (YouTube Analytics v2 + Instagram Insights),
  and $0/month auto-publishing to YouTube Shorts and Instagram Reels via direct APIs
  and 0-credit Netlify draft previews.
---

# ClipForge Agent Playbook

Use this skill inside a ClipForge workspace — or when a non-coder asks you to *"install https://github.com/Kaivon07/clipforge"* — to set up the workspace cleanly, scout trends, cut smooth 1080x1920 vertical Shorts/Reels from official original sources, adapt creative choices from live performance stats, and auto-publish at **$0/month** API cost.

For AI-led non-coder onboarding steps see [`AGENTS.md`](../../AGENTS.md), and for exact API setup screens see [API & Hosting Setup Guide](./references/setup-apis.md).

## 0. First-Time Setup (When User Has Not Initialized Yet)

1. Run `./install.sh` (or `pip install -e .`) and `clipforge doctor` (`docker compose up -d --build` if Docker is available and host tools are missing).
2. Ask the user in plain English (no code jargon): preset (`gaming` vs `podcast` vs custom creators), target platforms (`youtube`, `instagram`, or both), YouTube upload visibility preference (`private` [default — recommended for testing] or `public` only on explicit user opt-in), highlight-reranker model choice (`auto` [local → API → CLI → host agent], specific local server + model such as Ollama / LM Studio / llama.cpp, cloud API `openai`/`anthropic`/`gemini`, or `agent`), and channel/brand name & email (for `build/privacy_site/`). Confirm the user owns or has permission to reuse source footage before enabling publishing.
3. Run `clipforge init --preset <gaming|podcast> --youtube-privacy <private|public> --llm-provider <choice> [--llm-base-url "<URL>"] [--llm-model "<MODEL>"] --brand "<Name>" --email "<Email>" --non-interactive` and guide them through connecting YouTube, Instagram, and Netlify (`clipforge guide`). Mention `clipforge dashboard` so they can play rendered clips, review the 9-frame contact sheet (`*_sheet.jpg`), manage the queue, and view stats visually in their browser.

## 1. Check Setup & Live Stats First

1. Run `python clipforge.py doctor` if troubleshooting tools or credentials.
2. **Mandatory Stats-First Loop:** Before choosing today's clip, run:
   ```bash
   python clipforge.py stats
   ```
   (or `python clipforge.py scout`) and inspect `own_performance_feedback`:
   - `matched_clip_performance`
   - `duration_bucket_performance`
   - `render_mode_performance`
   - `trends_detected`
   - `adaptation_playbook` (`target_duration_sec`, `eligible_creators_not_in_last_3`, `recommended_creators_priority`, `adaptation_rules_for_next_clip`)
3. Adapt clip duration, `0-3.4s` opening hook (`--hook1`), framing mode (`split_cam` vs `blur_card`), and title/caption style to beat your channel baseline while rotating creators/topics and never overlapping previously used `(source_video_id, start_sec, end_sec)` segments in `post_history.json`.

## 2. Official-Source-Only Trend Discovery & Sourcing

* **Discovery vs. Sourcing Separation:** Web searches and discovery results show **what** is trending. Never download clips from third-party compilation, fan repost, or reaction channels.
* **Official Original Footage Only:** Download only from verified creator/streamer/podcast official channels (`/videos` or `/streams`, verified by `channel_id`) or official Twitch VODs.
* **Fast Section Downloads:** Use `yt-dlp --download-sections "*START-END"` plus `--write-auto-subs --sub-format json3 --sub-langs en` so you download `<= 90s` instead of multi-hour VODs.
* **Transcript, Multi-Signal & Agent-Fallback Reranking:** Run `python clipforge.py scout --multi-signal <youtube_url> --rerank` to fuse replay heatmap, live chat, transcript retention, and optional audio RMS peaks, then semantically rerank via any local model server (Ollama, LM Studio, llama.cpp, Jan), cloud API (`openai`/`anthropic`/`gemini`), installed CLI (`claude`/`gemini`/`codex`), or structured host-agent handoff. If output has `"needs_agent_rerank": true`, evaluate `candidates` using `agent_prompt` with your own active model (never skip!) and pass `--rerank-decision '<json>'` into `pipeline`.

## 3. Low-RAM 1080x1920 60fps Rendering & Visual QA

1. Extract a quick contact sheet/sample frames from the raw download and inspect them visually before setting `--crop` and `--cam-crop` coordinates.
2. Render with `clipforge.py render`:
   ```bash
   python clipforge.py render \
     --src assets/raw_clip.mp4 \
     --start 4.0 \
     --dur 22.0 \
     --mode split_cam \
     --cam-height 760 \
     --cam-crop "crop=420:320:0:0" \
     --crop "crop=iw*0.85:ih*0.92:iw*0.075:ih*0.04" \
     --hook1 "WHY NOBODY SAW THIS COMING" \
     --subs-json assets/raw_clip.en.json3 \
     --subs-offset 120.0 \
     --out clips/clip_001.mp4
   ```
   - Use `--cam-height 760` for streamer facecam + gameplay, or `--cam-height 960` for 50/50 2-speaker podcast splits.
   - Use `--mode blur_card` for single-speaker or fullscreen gameplay sources.
   - Keep `--cta ""` empty to avoid robotic banner overlays and keep ASS hook text pure ASCII.
3. **Mandatory 9-Frame Contact-Sheet QA & Rights Check:** Inspect the `*_sheet.jpg` 3×3 contact sheet (and optional 3-frame Vision QA output) emitted by `render_clip.py`, confirm you have rights/permission to republish, then queue via:
   ```bash
   python clipforge.py queue-add \
     --id clip_001 \
     --video clips/clip_001.mp4 \
     --youtube-title "..." \
     --youtube-description "..." \
     --instagram-caption "..."
   ```

## 4. $0/month Publishing Safeguards

* `python clipforge.py publish` validates queued items, applies exponential retry backoff and marks items `'failed'` after `CLIPFORGE_QUEUE_MAX_ATTEMPTS` (default 3) so errored items never head-of-line block later clips, uploads to YouTube Shorts (`YOUTUBE_PRIVACY` in `.env` — **note: Instagram Reels has no private/draft API and always posts publicly immediately**), and stages temporary MP4s onto Netlify using `?draft=true` (**0 deploy credits**) before publishing Instagram Reels and deleting the temporary deploy in `finally:`.
* **Housekeeping note:** `python clipforge.py publish --cleanup-unused` runs standalone under the publish lock without publishing any queued item.
* **Standalone commands & watchdog check (scheduled runs):** Never chain `&&` or prefix `CLIPFORGE_FFMPEG_THREADS=1 ` before `pipeline.py` or `autopost.py` (it already defaults to `1`), so prefix-based command approval matches cleanly. Whenever `pipeline.py` or `autopost.py` backgrounds, immediately set a one-shot `schedule` watchdog (`DurationSeconds=180` for `pipeline.py`, `150` for `autopost.py`, `TimerCondition=<task-id>`) so any low-priority/silent cancellation or hang wakes the agent up to check `manage_task` status and resume cleanly.
* For token-efficient agent runs, prefer `python clipforge.py scout --summary --compact` and `python clipforge.py scout --multi-signal <url> --rerank --summary --compact`.
* **YouTube `timedtext` HTTP 429 & Deno note:** Metadata fetches (`-J`) can still return `200 OK` while `--write-auto-subs` is throttled by a stricter sliding IP rate limit. Keep subtitle fetches low per run (max 1–3 videos) and wait 30–60 min on `429` instead of retry-looping. If Deno logs JS challenge errors (`TypeError: a.addOnDisposeCallback is not a function`), rebuild the worker container or update Deno/yt-dlp.
* Per-platform state in `queue.json` ensures `--platforms youtube` never prematurely closes out an Instagram upload, and prevents duplicate uploads on retries.
* Creative metadata (`start_sec`, `end_sec`, `duration_sec`, `creator`, `topic`/`game`, `render_mode`, `hook1`, `youtube_title`) is automatically persisted into `post_history.json` to power future `stats` runs.
