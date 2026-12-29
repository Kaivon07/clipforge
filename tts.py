"""Built-in local AI voiceover synthesis using Kokoro-82M FP32 (Apache 2.0 weights) via kokoro-onnx (MIT).

Model binaries stay out of Git (GitHub rejects normal files >100 MB) and download automatically
on first use with SHA-256 verification into ~/.cache/clipforge/tts/ (override via CLIPFORGE_TTS_CACHE_DIR).
"""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
import wave
from pathlib import Path

import requests

KOKORO_MODEL_NAME = "kokoro-v1.0.onnx"
KOKORO_MODEL_URL = f"https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/{KOKORO_MODEL_NAME}"
KOKORO_MODEL_SHA256 = "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5"

KOKORO_VOICES_NAME = "voices-v1.0.bin"
KOKORO_VOICES_URL = f"https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/{KOKORO_VOICES_NAME}"
KOKORO_VOICES_SHA256 = "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"

DEFAULT_VOICE = "af_heart"
MAX_MODEL_BYTES = 500 * 1024 * 1024  # Guard against oversized/runaway downloads (Kokoro FP32 is ~310 MB)


def _cache_dir(cache_dir: Path | str | None = None) -> Path:
    if cache_dir:
        return Path(cache_dir)
    env_dir = os.getenv("CLIPFORGE_TTS_CACHE_DIR", "").strip()
    return Path(env_dir) if env_dir else (Path.home() / ".cache" / "clipforge" / "tts")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _download_verified(url: str, dest: Path, expected_sha256: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".part", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    h = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as out_f, requests.get(url, stream=True, timeout=(15, 180)) as resp:
            resp.raise_for_status()
            cl = str(resp.headers.get("Content-Length") or "").strip() if hasattr(resp, "headers") else ""
            if cl.isdigit() and int(cl) > MAX_MODEL_BYTES:
                raise ValueError(f"{dest.name} Content-Length {cl} exceeds limit {MAX_MODEL_BYTES}")
            total = 0
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    total += len(chunk)
                    if total > MAX_MODEL_BYTES:
                        raise ValueError(f"{dest.name} exceeded max download size ({MAX_MODEL_BYTES} bytes)")
                    out_f.write(chunk)
                    h.update(chunk)
        digest = h.hexdigest()
        if digest != expected_sha256:
            raise ValueError(f"SHA-256 mismatch for {dest.name}: got {digest}, expected {expected_sha256}")
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def ensure_kokoro_models(cache_dir: Path | str | None = None) -> tuple[Path, Path]:
    """Ensure verified Kokoro-82M FP32 model and voices files exist locally; auto-download once if missing."""
    root = _cache_dir(cache_dir)
    model_path = root / KOKORO_MODEL_NAME
    voices_path = root / KOKORO_VOICES_NAME
    for path, url, sha in (
        (model_path, KOKORO_MODEL_URL, KOKORO_MODEL_SHA256),
        (voices_path, KOKORO_VOICES_URL, KOKORO_VOICES_SHA256),
    ):
        if path.is_file() and _sha256_file(path) == sha:
            continue
        _download_verified(url, path, sha)
    return model_path, voices_path


def clean_voiceover_text(text: str, max_chars: int = 240) -> str:
    s = re.sub(r"https?://\S+", "", str(text or ""))
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:max_chars].strip()


def synthesize_voiceover(
    text: str,
    out_wav: Path | str,
    *,
    voice: str = "",
    speed: float = 1.05,
    lang: str = "en-us",
    cache_dir: Path | str | None = None,
) -> Path:
    """Synthesize a crisp local PCM 16-bit WAV voiceover using Kokoro-82M FP32."""
    clean = clean_voiceover_text(text)
    if not clean:
        raise ValueError("Voiceover text is empty after cleaning")
    out_path = Path(out_wav)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    model_path, voices_path = ensure_kokoro_models(cache_dir=cache_dir)

    import numpy as np
    from kokoro_onnx import Kokoro

    chosen_voice = (voice or os.getenv("CLIPFORGE_TTS_VOICE", "") or DEFAULT_VOICE).strip()
    safe_speed = max(0.7, min(1.4, float(speed)))
    kokoro = Kokoro(str(model_path), str(voices_path))
    samples, sample_rate = kokoro.create(clean, voice=chosen_voice, speed=safe_speed, lang=lang)
    pcm = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
    pcm16 = (pcm * 32767.0).astype("<i2")
    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm16.tobytes())
    return out_path
