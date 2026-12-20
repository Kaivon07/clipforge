#!/usr/bin/env python3
"""One-time OAuth 2.0 sign-in for YouTube Data API v3 + YouTube Analytics API v2."""

import argparse
import os
import tempfile
from pathlib import Path
from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

def _resolve_base_dir() -> Path:
    env_dir = os.getenv("CLIPFORGE_BASE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    cur = Path.cwd().resolve()
    for p in (cur, *cur.parents):
        if (p / ".env").exists() or (p / "creators.json").exists():
            return p
    return Path(__file__).resolve().parent


BASE_DIR = _resolve_base_dir()
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]


def _atomic_write_secret(path: Path, payload: str) -> None:
    """Atomically write secret JSON with strict 0600 mode from creation (no readable race)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main() -> None:
    ap = argparse.ArgumentParser(description="YouTube Data + Analytics OAuth 2.0 setup.")
    ap.add_argument(
        "--reauth",
        action="store_true",
        help="Force fresh browser consent (use after switching OAuth app to In production or adding scopes)",
    )
    args = ap.parse_args()

    load_dotenv(BASE_DIR / ".env", override=True)
    secret_path = BASE_DIR / os.getenv("YOUTUBE_CLIENT_SECRET", "secrets/client_secret.json")
    token_path = BASE_DIR / os.getenv("YOUTUBE_TOKEN_FILE", "secrets/youtube_token.json")
    token_path.parent.mkdir(parents=True, exist_ok=True)

    if not secret_path.exists():
        raise FileNotFoundError(
            f"Missing OAuth client file: {secret_path}\n"
            "Download your OAuth Desktop App JSON from Google Cloud Console and save it there."
        )

    creds = None
    if token_path.exists() and not args.reauth:
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token and not args.reauth:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(str(secret_path), SCOPES)
            creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
        _atomic_write_secret(token_path, creds.to_json())

    yt = build("youtube", "v3", credentials=creds)
    resp = yt.channels().list(part="snippet,statistics", mine=True).execute()
    items = resp.get("items", [])
    if not items:
        print("Authorized, but no YouTube channel was returned for this Google account.")
        return
    ch = items[0]
    print(f"Authorized YouTube channel: {ch['snippet']['title']} (id={ch['id']})")
    print(f"Token saved to: {token_path}")


if __name__ == "__main__":
    main()
