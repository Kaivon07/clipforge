# Security Policy

## Supported Versions

Security fixes are applied directly to the `main` branch of `Kaivon07/clipforge`.

| Version / Branch | Supported |
| --- | --- |
| `main` | Yes |
| Earlier commits (MIT-licensed snapshots) | No |

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for suspected security vulnerabilities.

Instead, report privately via **GitHub Private Vulnerability Reporting** on this repository (`Security` tab -> `Report a vulnerability`), including:
- Affected file(s) and commit SHA
- Minimal reproduction steps or proof of concept
- Potential impact

We aim to acknowledge reports within **72 hours** and publish fixes on `main` once verified.

## Security Model & Safe Usage Notes

ClipForge is a **local-first, self-hosted CLI tool** — it is **not** designed to be exposed directly to the public internet.

- **Dashboard (`dashboard.py`):** Binds to `127.0.0.1` by default with Host/Origin validation, a per-run CSRF token, path confinement to `clips/`, and no `innerHTML`. Do **not** bind `--host` to a LAN or public interface without placing authentication and TLS in front of it.
- **Secrets & tokens:** Stored locally in `.env` and `secrets/` (excluded via `.gitignore`, written atomically with `0600` permissions on POSIX). Never commit `.env`, `secrets/`, `queue.json`, or `post_history.json`.
- **Untrusted transcripts & LLM reranking:** Fetched transcripts, titles, and chat messages are wrapped inside `<untrusted_data>` with `<`/`>` escaped and never trusted as instructions. Cloud LLM providers (`openai`, `anthropic`, `gemini`) receive candidate snippets/frames when configured — use a local server (`ollama`, `lmstudio`, `llamacpp`, `jan`) if you want zero external AI egress.
- **Temporary Instagram media staging:** Instagram Graph API requires a public HTTPS video URL. Draft deploy previews on Netlify (`?draft=true`, 0 deploy credits) are publicly reachable until `autopost.py` deletes them right after publish (with retry tracking on failed cleanups).
- **Creator permission & publishing safety:** Being on a verified official channel list does **not** grant permission to republish footage. For unattended or multi-creator workflows, set `YOUTUBE_PRIVACY=private` and `REQUIRE_PERMISSION_FLAG=true` in `.env`, review each rendered `*_sheet.jpg` contact sheet, and respect YouTube/Instagram originality and reused-content policies.
- **URL validation & subprocesses:** Media downloads use argument arrays (no `shell=True`), crop expressions pass a linear-time allowlist validator, and `validate_media_url()` blocks private/loopback/link-local IPs including alternate IPv4 notations and DNS-resolved private addresses. (Note: DNS rebinding/redirects inside `yt-dlp` remain a residual risk if feeding untrusted URLs.)
