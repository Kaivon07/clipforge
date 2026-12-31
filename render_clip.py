#!/usr/bin/env python3
"""
Low-RAM 1080x1920 vertical clip renderer (runs locally or inside clipforge-worker).

Features:
  - Preserves native source FPS up to 60fps CFR (-fps_mode cfr).
  - Single-pass FFmpeg filter graph + ASS captions + dynaudnorm audio normalization.
  - Exact post-input seek + setpts=PTS-STARTPTS for zero opening stutter & lip-sync lock.
  - Supports both `split_cam` (configurable --cam-height: e.g. 760 gaming or 960 podcast)
    and `blur_card` (16:9 / single-speaker centered over blurred background).
  - Dynamic active-word yellow captions from YouTube .en.json3 subtitles (--subs-json).
  - Extracts 9 verification frames + 3x3 contact sheet + automated media QA (black/freeze/audio/dims).
"""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

BUILTIN_CROP_DEFAULTS = {
    "split_cam_top_left": {
        "mode": "split_cam",
        "cam_height": 760,
        "cam_crop": "crop=iw*0.26:ih*0.30:iw*0.02:ih*0.03",
        "crop": "crop=iw*0.78:ih*0.94:iw*0.11:ih*0.03",
    },
    "blur_card_gameplay": {
        "mode": "blur_card",
        "cam_height": 760,
        "cam_crop": "",
        "crop": "crop=iw*0.86:ih*0.94:iw*0.07:ih*0.03",
    },
}


def load_crop_profile(name: str, profiles_file: str = "") -> dict:
    """Resolve creator or layout profile from crop_profiles.json (with built-in fallback)."""
    if not name:
        return {}
    candidates = [Path(profiles_file)] if profiles_file else []
    candidates.extend([
        Path(__file__).resolve().parent / "crop_profiles.json",
        Path(sysconfig.get_path("data")) / "share" / "clipforge" / "crop_profiles.json",
    ])
    data: dict = {}
    for cand in candidates:
        if cand and cand.exists():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                break
            except Exception:
                pass
    defaults = data.get("defaults") or BUILTIN_CROP_DEFAULTS
    creators = data.get("creators") or {}
    low = name.strip().lower()
    for c_key, c_cfg in creators.items():
        if c_key.lower() == low:
            prof_name = c_cfg.get("profile", "")
            base = dict(defaults.get(prof_name, {}))
            base.update({k: v for k, v in c_cfg.items() if k in ("mode", "cam_height", "cam_crop", "crop")})
            return base
    for d_key, d_cfg in defaults.items():
        if d_key.lower() == low:
            return dict(d_cfg)
    return {}


def detect_keep_segments(
    src: Path,
    start: float,
    dur: float,
    noise_db: float = -42.0,
    min_silence: float = 1.4,
) -> list[tuple[float, float]]:
    """Gently trim only long dead-air pockets (>=1.4s at -42dB) while keeping natural speech rhythm intact."""
    end = start + dur
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-hide_banner",
                "-ss", f"{start:.3f}", "-t", f"{dur:.3f}",
                "-i", str(src),
                "-af", f"silencedetect=noise={noise_db:.1f}dB:d={min_silence:.2f}",
                "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            timeout=45,
        )
    except Exception:
        return [(start, end)]

    silences: list[tuple[float, float]] = []
    cur_s: float | None = None
    for line in proc.stderr.splitlines():
        m_s = re.search(r"silence_start:\s*([\d.]+)", line)
        if m_s:
            cur_s = float(m_s.group(1))
        m_e = re.search(r"silence_end:\s*([\d.]+)", line)
        if m_e and cur_s is not None:
            sil_s = start + max(0.0, cur_s + 0.25)
            sil_e = start + min(dur, float(m_e.group(1)) - 0.25)
            if sil_e - sil_s >= 0.85:
                silences.append((sil_s, sil_e))
            cur_s = None

    if not silences:
        return [(start, end)]

    keeps: list[tuple[float, float]] = []
    cursor = start
    for s_beg, s_end in silences:
        if s_beg > cursor + 1.0:
            keeps.append((round(cursor, 3), round(s_beg, 3)))
        cursor = max(cursor, s_end)
    if end > cursor + 1.0:
        keeps.append((round(cursor, 3), round(end, 3)))

    active_total = sum(e - s for s, e in keeps)
    if not keeps or active_total < 8.0 or (dur - active_total) < 1.2:
        return [(start, end)]
    return keeps


def remap_words_for_segments(words: list[dict], clip_start: float, keep_segments: list[tuple[float, float]]) -> tuple[list[dict], float]:
    """Map word timestamps onto the compressed timeline after dead-air jump-cuts."""
    total_dur = round(sum(e - s for s, e in keep_segments), 3)
    if len(keep_segments) <= 1:
        return words, total_dur
    remapped: list[dict] = []
    for w in words:
        orig_abs_s = clip_start + w["start"]
        orig_abs_e = clip_start + w["end"]
        out_cursor = 0.0
        for seg_s, seg_e in keep_segments:
            seg_len = seg_e - seg_s
            if orig_abs_e > seg_s and orig_abs_s < seg_e:
                ns = out_cursor + max(0.0, orig_abs_s - seg_s)
                ne = out_cursor + min(seg_len, max(orig_abs_s - seg_s + 0.14, orig_abs_e - seg_s))
                remapped.append({"word": w["word"], "start": round(ns, 3), "end": round(ne, 3)})
                break
            out_cursor += seg_len
    return remapped, total_dur


_SAFE_CROP_CHARS_RE = re.compile(r"^[0-9.in_wh+\-*/()]+$")
_SAFE_CROP_ATOM_RE = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?|in_[wh]|i[wh]|[wh])$")


def _is_safe_crop_term(term: str) -> bool:
    """Linear-time (ReDoS-free) validator for a single FFmpeg crop arithmetic term."""
    compact = re.sub(r"\s+", "", term)
    if not compact or not _SAFE_CROP_CHARS_RE.match(compact):
        return False
    atoms = [tok for tok in re.split(r"[+\-*/()]+", compact) if tok]
    return bool(atoms) and all(_SAFE_CROP_ATOM_RE.match(tok) for tok in atoms)


def validate_crop_filter(expr: str, label: str = "crop") -> str:
    """Strictly allow only safe single FFmpeg crop=w:h[:x:y] expressions to prevent filtergraph injection."""
    s = str(expr or "").strip()
    if not s:
        raise ValueError(f"{label} filter expression cannot be empty")
    if not s.startswith("crop="):
        raise ValueError(f"{label} must start with 'crop=' (got {s!r})")
    body = s[len("crop="):]
    if any(ch in body for ch in (",", ";", "[", "]", "'", '"', "\\", "\n", "\r", "=", "`", "$")):
        raise ValueError(f"Unsafe characters in {label} filter expression: {s!r}")
    parts = body.split(":")
    if len(parts) not in (2, 4):
        raise ValueError(f"{label} must have 2 or 4 colon-separated terms (crop=w:h[:x:y]): {s!r}")
    for part in parts:
        if not part.strip() or not _is_safe_crop_term(part):
            raise ValueError(f"Invalid term {part!r} in {label} filter expression: {s!r}")
    return f"crop={':'.join(p.strip() for p in parts)}"


def has_audio_stream(src: Path) -> bool:
    """Return True if ffprobe detects an audio stream; warn loudly on stderr if ffprobe itself fails."""
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=index",
                "-of", "csv=p=0", str(src),
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return bool(out.strip())
    except Exception as exc:
        print(f"[render_clip] WARNING: ffprobe audio check failed for {src} ({type(exc).__name__}: {exc}); falling back to silent audio.", file=sys.stderr)
        return False


def build_trim_preamble(
    keep_segments: list[tuple[float, float]],
    target_fps: int,
    *,
    has_audio: bool = True,
) -> tuple[str, str, str]:
    """Build single-segment or concat multi-segment [v] and [a] streams cleanly (supports video-only sources)."""
    if len(keep_segments) <= 1:
        s0, e0 = keep_segments[0]
        dur = max(0.5, e0 - s0)
        if has_audio:
            pre = (
                f"[0:v]trim=start={s0:.3f}:duration={dur:.3f},setpts=PTS-STARTPTS,fps={target_fps}[vbase];"
                f"[0:a]atrim=start={s0:.3f}:duration={dur:.3f},asetpts=PTS-STARTPTS[abase];"
            )
        else:
            pre = (
                f"[0:v]trim=start={s0:.3f}:duration={dur:.3f},setpts=PTS-STARTPTS,fps={target_fps}[vbase];"
                f"anullsrc=channel_layout=stereo:sample_rate=44100:d={dur:.3f}[abase];"
            )
        return pre, "[vbase]", "[abase]"

    parts: list[str] = []
    concat_in: list[str] = []
    for idx, (s_i, e_i) in enumerate(keep_segments):
        d_i = max(0.3, e_i - s_i)
        parts.append(f"[0:v]trim=start={s_i:.3f}:duration={d_i:.3f},setpts=PTS-STARTPTS,fps={target_fps}[vs{idx}];")
        if has_audio:
            parts.append(f"[0:a]atrim=start={s_i:.3f}:duration={d_i:.3f},asetpts=PTS-STARTPTS[as{idx}];")
        else:
            parts.append(f"anullsrc=channel_layout=stereo:sample_rate=44100:d={d_i:.3f}[as{idx}];")
        concat_in.append(f"[vs{idx}][as{idx}]")
    parts.append(f"{''.join(concat_in)}concat=n={len(keep_segments)}:v=1:a=1[vbase][abase];")
    return "".join(parts), "[vbase]", "[abase]"


def resolve_fonts_dir(cli_dir: str) -> str:
    """Locate a valid fonts directory across Docker/Linux, macOS, and Windows (empty string if none)."""
    if cli_dir and Path(cli_dir).exists():
        return cli_dir
    cands = [
        "/app/fonts",
        str(Path(__file__).resolve().parent / "fonts"),
        "/usr/share/fonts",
        "/usr/local/share/fonts",
        "/Library/Fonts",
        "/System/Library/Fonts",
    ]
    windir = os.getenv("WINDIR", "").strip()
    if windir:
        cands.append(str(Path(windir) / "Fonts"))
    cands.append("C:/Windows/Fonts")
    for cand in cands:
        if Path(cand).exists():
            return cand
    return ""


def _resolve_x264_preset() -> str:
    allowed = {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium"}
    raw = os.getenv("CLIPFORGE_X264_PRESET", "").strip().lower()
    if raw in allowed:
        return raw
    return "veryfast" if (os.cpu_count() or 2) <= 2 else "fast"


def _escape_ffmpeg_filter_path(path_val: str | Path) -> str:
    """Single-quote and escape FFmpeg filtergraph paths (Windows drive colons, apostrophes, spaces, brackets, equals)."""
    s = str(path_val).replace("\\", "/")
    s = s.replace(":", r"\:")
    s = s.replace("'", r"'\\\''")
    return f"'{s}'"


def run(cmd: list) -> None:
    subprocess.run([str(x) for x in cmd], check=True)


def detect_source_fps(src: Path, cap_fps: int = 60) -> int:
    """Detect source stream FPS and snap cleanly to 30 or 60fps CFR."""
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=avg_frame_rate,r_frame_rate",
                "-of", "json", str(src),
            ],
            text=True,
        )
        stream = json.loads(out).get("streams", [{}])[0]
        rate_str = stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "60/1"
        num, den = (rate_str.split("/") + ["1"])[:2]
        val = float(num) / max(1.0, float(den))
        if val >= 48.0:
            return min(cap_fps, 60)
        return 30
    except Exception:
        return 30


def clean_subtitle_text(text: str) -> str:
    """Clean smart quotes and strip control chars / ASS braces while preserving UTF-8 scripts (e.g. Hindi/Devanagari)."""
    replacements = {
        "\u2014": "-",
        "\u2013": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2026": "...",
    }
    for k, v in replacements.items():
        text = text.replace(k, v)
    text = re.sub(r"[{}]", "", text)
    text = re.sub(r"\\[NnHh]", " ", text)
    return "".join(ch for ch in text if ord(ch) >= 32 and ch != "\x7f").strip()


clean_ascii = clean_subtitle_text


def ass_time(t: float) -> str:
    total_cs = max(0, int(round(max(0.0, t) * 100)))
    h, rem = divmod(total_cs, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def extract_json3_words(json3_path: Path, clip_start: float, clip_dur: float, subs_offset: float = 0.0) -> list[dict]:
    """Extract word-level timestamps in [subs_offset + clip_start, subs_offset + clip_start + clip_dur]."""
    data = json.loads(json3_path.read_text(encoding="utf-8", errors="ignore"))
    events = data.get("events", [])
    start_ms = (subs_offset + clip_start) * 1000.0
    end_ms = (subs_offset + clip_start + clip_dur) * 1000.0
    raw_words = []

    for ev_idx, ev in enumerate(events):
        t0 = ev.get("tStartMs")
        segs = ev.get("segs")
        if t0 is None or not segs:
            continue
        ev_dur = float(ev.get("dDurationMs") or 0.0)
        next_ev_t0 = None
        for nxt in events[ev_idx + 1 :]:
            if nxt.get("tStartMs") is not None:
                next_ev_t0 = float(nxt["tStartMs"])
                break
        ev_end = (t0 + ev_dur) if ev_dur > 0 else (next_ev_t0 if next_ev_t0 and next_ev_t0 > t0 else t0 + 3000.0)
        for s_idx, seg in enumerate(segs):
            txt = clean_subtitle_text(seg.get("utf8", "").replace("\n", " "))
            txt = txt.replace(">>", " ").strip()
            if not txt or (txt.startswith("[") and txt.endswith("]")):
                continue
            w_start_ms = float(t0 + (seg.get("tOffsetMs") or 0))
            if w_start_ms < start_ms - 120 or w_start_ms >= end_ms:
                continue
            nxt_off = None
            for ns in segs[s_idx + 1 :]:
                if ns.get("tOffsetMs") is not None:
                    nxt_off = float(t0 + ns["tOffsetMs"])
                    break
            seg_end_ms = nxt_off if (nxt_off is not None and nxt_off > w_start_ms) else ev_end
            parts = [p for p in txt.split(" ") if p]
            if not parts:
                continue
            span_sec = min(max(0.18 * len(parts), (seg_end_ms - w_start_ms) / 1000.0), 0.42 * len(parts))
            step_sec = span_sec / len(parts)
            for idx, part in enumerate(parts):
                raw_words.append({
                    "word": part,
                    "start": max(0.0, (w_start_ms - start_ms) / 1000.0 + idx * step_sec),
                })

    if not raw_words:
        return []

    raw_words.sort(key=lambda w: w["start"])
    for i, w in enumerate(raw_words):
        nxt = raw_words[i + 1]["start"] if i + 1 < len(raw_words) else min(clip_dur, w["start"] + 0.45)
        w["end"] = min(clip_dur, nxt, max(w["start"] + 0.14, min(clip_dur, w["start"] + 0.75)))
    return raw_words


def build_word_caption_events(words: list[dict], y_pos: int = 1480) -> list[str]:
    """Group into 2-3 word chunks (breaking on >0.8s pauses) and highlight the active spoken word in bright yellow."""
    events = []
    i = 0
    while i < len(words):
        chunk_start = i
        chunk = [words[i]]
        for nxt_w in words[i + 1 : i + 3]:
            if float(nxt_w["start"]) - float(chunk[-1]["end"]) > 0.8:
                break
            chunk.append(nxt_w)
        if sum(len(x["word"]) for x in chunk) > 16 and len(chunk) > 2:
            chunk = chunk[:2]
        i += len(chunk)

        for active_idx, active_word in enumerate(chunk):
            st_t = float(active_word["start"])
            en_t = min(float(active_word["end"]), st_t + 0.9)
            g_idx = chunk_start + active_idx
            if g_idx + 1 < len(words):
                en_t = min(en_t, float(words[g_idx + 1]["start"]))
            if en_t <= st_t:
                continue
            st = ass_time(st_t)
            en = ass_time(en_t)
            if st == en:
                continue
            rendered_tokens = []
            for j, w in enumerate(chunk):
                token = re.sub(r"[{}]", "", w["word"]).upper()
                if j == active_idx:
                    rendered_tokens.append(f"{{\\1c&H0000EAFF&\\fscx108\\fscy108}}{token}{{\\1c&H00FFFFFF&\\fscx100\\fscy100}}")
                else:
                    rendered_tokens.append(token)
            line = " ".join(rendered_tokens)
            events.append(f"Dialogue: 3,{st},{en},WordCap,,0,0,0,,{{\\an5\\pos(540,{y_pos})}}{line}")
    return events


def write_ass(
    ass_path: Path,
    hook1: str,
    hook2: str,
    cta: str,
    dur: float,
    words: list[dict],
    mode: str,
    hook_font: str = "Poppins",
    cap_font: str = "Poppins",
    platform_preset: str = "universal",
    context_card: str = "",
) -> None:
    ev = []
    h1 = clean_subtitle_text(hook1)
    h2 = clean_subtitle_text(hook2)
    bottom = clean_subtitle_text(cta)
    ctx_txt = clean_subtitle_text(context_card)[:110]

    hook_y = 220 if mode == "blur_card" else 170
    if h1 and h2 and h1.lower() != h2.lower():
        ev.append(f"Dialogue: 2,0:00:00.00,0:00:01.70,HookText,,0,0,0,,{{\\an5\\pos(540,{hook_y})}}{h1}")
        ev.append(f"Dialogue: 2,0:00:01.70,{ass_time(min(dur, 3.6))},HookText,,0,0,0,,{{\\an5\\pos(540,{hook_y})}}{h2}")
    elif h1:
        ev.append(f"Dialogue: 2,0:00:00.00,{ass_time(min(dur, 3.4))},HookText,,0,0,0,,{{\\an5\\pos(540,{hook_y})}}{h1}")

    if words:
        if platform_preset == "instagram":
            cap_y = 1440 if mode == "blur_card" else 1400
        elif platform_preset == "youtube":
            cap_y = 1500 if mode == "blur_card" else 1455
        else:
            cap_y = 1530 if mode == "blur_card" else 1480
        ev.extend(build_word_caption_events(words, y_pos=cap_y))

    if bottom:
        st = ass_time(max(0.0, dur - 2.6))
        en = ass_time(dur)
        ev.append(f"Dialogue: 2,{st},{en},SubHint,,0,0,0,,{{\\an5\\pos(540,1610)}}{bottom}")

    if ctx_txt:
        ctx_y = 330 if mode == "blur_card" else 270
        ev.append(f"Dialogue: 2,0:00:00.00,{ass_time(min(dur, 4.2))},ContextCard,,0,0,0,,{{\\an5\\pos(540,{ctx_y})\\fad(120,240)}}{ctx_txt}")

    safe_hook_font = re.sub(r"[^A-Za-z0-9 _-]", "", str(hook_font or "")).strip()[:48] or "Poppins"
    safe_cap_font = re.sub(r"[^A-Za-z0-9 _-]", "", str(cap_font or "")).strip()[:48] or "Poppins"
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: HookText,{safe_hook_font},54,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,6,3,5,40,40,0,1
Style: ContextCard,{safe_cap_font},34,&H0000EAFF,&H000000FF,&H00121212,&HB0121212,1,0,0,0,100,100,0,0,3,12,0,5,70,70,0,1
Style: WordCap,{safe_cap_font},64,&H00FFFFFF,&H000000FF,&H00000000,&H90000000,1,0,0,0,100,100,0,0,1,7,3,5,40,40,0,1
Style: SubHint,{safe_hook_font},38,&H00E8E8E8,&H000000FF,&H00000000,&H90000000,1,0,0,0,100,100,0,0,1,4,2,5,40,40,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ass_path.write_text(header + "\n".join(ev) + "\n", encoding="utf-8")


def _qa_sample_timestamps(dur: float) -> list[float]:
    """Return 9 QA timestamps: 3 beginning (~1s in), 3 middle, and 3 near the end."""
    d = max(1.0, float(dur))
    if d < 9.0:
        return [round(max(0.2, min(d - 0.2, d * (0.08 + 0.84 * i / 8.0))), 2) for i in range(9)]
    mid = d * 0.5
    step = min(1.0, d * 0.06)
    beg = [min(d * 0.28, 1.0 + i * step) for i in range(3)]
    mid_ts = [mid - step, mid, mid + step]
    end_ts = [max(d * 0.72, d - 1.0 - (2 - i) * step) for i in range(3)]
    return [round(max(0.2, min(d - 0.25, t)), 2) for t in (beg + mid_ts + end_ts)]


def run_media_qa(out_path: Path, probe: dict, *, expect_audio: bool = True) -> dict:
    """Lightweight post-render QA checking 1080x1920 dims, audio presence, black frames, and freeze frames."""
    issues: list[str] = []
    streams = probe.get("streams") or []
    v_streams = [s for s in streams if s.get("codec_type") == "video"]
    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not v_streams:
        issues.append("missing_video_stream")
    else:
        vs = v_streams[0]
        if int(vs.get("width") or 0) != 1080 or int(vs.get("height") or 0) != 1920:
            issues.append(f"unexpected_dims:{vs.get('width')}x{vs.get('height')}")
    dur = float((probe.get("format") or {}).get("duration") or 0.0)
    if dur < 0.5:
        issues.append(f"too_short:{dur:.2f}s")
    if expect_audio and not a_streams:
        issues.append("missing_audio_stream")

    black_sec = 0.0
    freeze_sec = 0.0
    scan_ok = True
    if os.getenv("CLIPFORGE_MEDIA_QA", "1").strip().lower() not in ("0", "false", "no", "off"):
        try:
            proc = subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-nostats", "-threads", "1", "-i", str(out_path),
                    "-vf", "blackdetect=d=0.6:pix_th=0.08,freezedetect=n=-50dB:d=2.0",
                    "-an", "-f", "null", "-",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            if proc.returncode != 0:
                scan_ok = False
                issues.append(f"qa_scan_failed:rc={proc.returncode}")
            else:
                err = proc.stderr or ""
                for m in re.finditer(r"black_duration:([0-9.]+)", err):
                    black_sec += float(m.group(1))
                for m in re.finditer(r"freeze_duration:\s*([0-9.]+)", err):
                    freeze_sec += float(m.group(1))
                if black_sec >= 0.8:
                    issues.append(f"black_frames:{black_sec:.2f}s")
                if freeze_sec >= 2.5:
                    issues.append(f"frozen_frames:{freeze_sec:.2f}s")
        except Exception as exc:
            scan_ok = False
            issues.append(f"qa_scan_error:{type(exc).__name__}")
    return {
        "ok": len(issues) == 0,
        "scan_ok": scan_ok,
        "issues": issues,
        "black_sec": round(black_sec, 2),
        "freeze_sec": round(freeze_sec, 2),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Render 1080x1920 CFR Short/Reel with dynamic word captions")
    ap.add_argument("--src", required=True, help="Input video file path")
    ap.add_argument("--start", type=float, required=True, help="Clip start time inside --src (seconds)")
    ap.add_argument("--dur", type=float, default=20.0, help="Target clip length in seconds")
    ap.add_argument("--fps", type=int, default=0, help="Target FPS (0 = preserve native 30 or 60fps)")
    ap.add_argument("--mode", choices=["blur_card", "split_cam"], default="")
    ap.add_argument("--crop-profile", default="", help="Creator or layout name in crop_profiles.json (auto-sets mode/crops)")
    ap.add_argument("--crop-profiles-file", default="", help="Optional path to crop_profiles.json")
    ap.add_argument("--cam-height", type=int, default=0, help="Top panel height for split_cam (e.g. 760 gaming, 960 podcast)")
    ap.add_argument("--crop", default="", help="Main/bottom content FFmpeg crop filter")
    ap.add_argument("--cam-crop", default="", help="Top panel FFmpeg crop filter (required for split_cam)")
    ap.add_argument("--trim-dead-air", action="store_true", help="Detect & cut silent dead-air pockets while keeping captions synced")
    ap.add_argument("--platform-preset", choices=["universal", "youtube", "instagram"], default="universal", help="Safe-zone subtitle offset preset")
    ap.add_argument("--hook1", required=True, help="Pure ASCII 0-1.7s hook headline")
    ap.add_argument("--hook2", default="", help="Optional second beat 1.7-3.6s hook headline")
    ap.add_argument("--cta", default="", help="Optional closing prompt (leave empty to avoid static CTA bars)")
    ap.add_argument("--context-card", default="", help="Optional 1-line commentary/context badge shown during the opening ~4.2s")
    ap.add_argument("--voiceover-audio", default="", help="Optional local WAV/MP3 AI voiceover mixed at 0s (ducks source audio while playing)")
    ap.add_argument("--voiceover-text", default="", help="Optional short commentary text synthesized locally via built-in Kokoro-82M FP32")
    ap.add_argument("--voice", default="", help="Optional Kokoro voice ID (default: af_heart; e.g. am_adam, af_bella, bm_george)")
    ap.add_argument("--subs-json", default="", help="Optional YouTube .en.json3 path for dynamic spoken captions")
    ap.add_argument("--subs-offset", type=float, default=0.0, help="Original start second if trimmed with --download-sections")
    ap.add_argument("--fonts-dir", default=os.getenv("CLIPFORGE_FONTS_DIR", ""), help="Directory containing fonts")
    ap.add_argument("--hook-font", default="Poppins", help="Font name for opening hook")
    ap.add_argument("--cap-font", default="Poppins", help="Font name for word captions")
    ap.add_argument("--out", required=True, help="Output MP4 path")
    ap.add_argument("--thumb-out", default="", help="Optional cover thumbnail JPEG output path")
    ap.add_argument("--thumb-at", type=float, default=0.8, help="Timestamp (sec inside output) for cover thumbnail")
    ap.add_argument("--verify-dir", default=str(Path(tempfile.gettempdir()) / "clipforge_verify"), help="Directory for 9-frame contact sheet & QA frames")
    ap.add_argument("--strict-qa", action="store_true", help="Exit non-zero if automated media_qa fails")
    args = ap.parse_args()

    prof = load_crop_profile(args.crop_profile, args.crop_profiles_file)
    explicit_crop = bool((args.crop or "").strip())
    explicit_cam_crop = bool((args.cam_crop or "").strip())
    explicit_cam_height = args.cam_height > 0
    args.mode = args.mode or prof.get("mode") or "blur_card"
    args.cam_height = args.cam_height if explicit_cam_height else int(prof.get("cam_height") or 760)
    args.hook_font = re.sub(r"[^A-Za-z0-9 _-]", "", str(args.hook_font or "")).strip() or "Poppins"
    args.cap_font = re.sub(r"[^A-Za-z0-9 _-]", "", str(args.cap_font or "")).strip() or "Poppins"
    out_p, src_p = Path(args.out), Path(args.src)
    if out_p.resolve() == src_p.resolve() or (out_p.exists() and src_p.exists() and os.path.samefile(out_p, src_p)):
        raise ValueError("--out path must not be the same file as --src (would overwrite input)")
    args.crop = validate_crop_filter(args.crop or prof.get("crop") or "crop=iw*0.78:ih*0.94:iw*0.11:ih*0.03", "--crop")
    raw_cam_crop = args.cam_crop or prof.get("cam_crop") or ""
    args.cam_crop = validate_crop_filter(raw_cam_crop, "--cam-crop") if raw_cam_crop else ""

    for _fname, _fval in (("--start", args.start), ("--dur", args.dur), ("--subs-offset", args.subs_offset), ("--thumb-at", args.thumb_at)):
        if not math.isfinite(float(_fval)):
            raise ValueError(f"{_fname} must be a finite number (got {_fval!r})")
    if args.start < 0:
        raise ValueError(f"--start must be >= 0 (got {args.start})")
    if args.dur <= 0 or args.dur > 180.0:
        raise ValueError(f"--dur must be in (0, 180] seconds (got {args.dur})")
    if args.fps != 0 and (args.fps < 1 or args.fps > 60):
        raise ValueError(f"--fps must be 0 (auto) or in 1..60 (got {args.fps})")

    src_path = Path(args.src)
    target_fps = args.fps if args.fps > 0 else detect_source_fps(src_path)
    source_has_audio = has_audio_stream(src_path)
    raw_threads = os.getenv("CLIPFORGE_FFMPEG_THREADS", "1").strip().lower()
    if raw_threads == "auto":
        ff_threads = str(max(1, min(4, (os.cpu_count() or 2) // 2)))
    else:
        ff_threads = str(max(1, min(8, int(raw_threads or "1"))))
    x264_preset = _resolve_x264_preset()
    fonts_dir = resolve_fonts_dir(args.fonts_dir)

    vdir = Path(args.verify_dir)
    vdir.mkdir(parents=True, exist_ok=True)

    keep_segments = (
        detect_keep_segments(src_path, args.start, args.dur)
        if args.trim_dead_air
        else [(args.start, args.start + args.dur)]
    )

    words = []
    subs_missing = False
    if args.subs_json:
        sp = Path(args.subs_json)
        if sp.exists():
            words = extract_json3_words(sp, args.start, args.dur, args.subs_offset)
        else:
            subs_missing = True
            print(f"[render_clip] WARNING: --subs-json not found ({sp}); rendering without captions.", file=sys.stderr)

    words, final_dur = remap_words_for_segments(words, args.start, keep_segments)

    reframe_info: dict = {}
    if args.mode == "split_cam" and not explicit_cam_crop:
        fc_reason = "detection_error"
        try:
            import smart_reframe as _sr
            top_h_probe = max(320, min(1400, int(args.cam_height)))
            fc_info = _sr.detect_facecam_box(src_path, args.start, args.dur, cam_w_out=1080, cam_h_out=top_h_probe)
            fc_reason = str(fc_info.get("reason") or "not_found")
            if fc_info.get("found") and fc_info.get("cam_crop"):
                args.cam_crop = validate_crop_filter(fc_info["cam_crop"], "--cam-crop")
                if not explicit_crop and fc_info.get("gameplay_crop"):
                    args.crop = validate_crop_filter(fc_info["gameplay_crop"], "--crop")
                if not explicit_cam_height and fc_info.get("cam_height"):
                    args.cam_height = max(560, min(800, int(fc_info["cam_height"])))
                reframe_info = {"mode": "split_cam_auto_facecam", "shots": [fc_info]}
            else:
                # Never silently slice a face using a blind hardcoded corner preset.
                args.mode = "blur_card"
                reframe_info = {"mode": f"wide_fit_fallback:{fc_reason}", "shots": []}
        except Exception as exc:
            args.mode = "blur_card"
            reframe_info = {"mode": f"wide_fit_fallback:{fc_reason}:{type(exc).__name__}", "shots": []}

    with tempfile.TemporaryDirectory(prefix="clipforge_work_") as work_tmp:
        ass = Path(work_tmp) / "sub.ass"
        write_ass(
            ass,
            args.hook1,
            args.hook2,
            args.cta,
            final_dur,
            words,
            args.mode,
            hook_font=args.hook_font,
            cap_font=args.cap_font,
            platform_preset=args.platform_preset,
            context_card=args.context_card,
        )

        esc_ass = _escape_ffmpeg_filter_path(ass)
        ass_expr = f"ass={esc_ass}:fontsdir={_escape_ffmpeg_filter_path(fonts_dir)}" if fonts_dir else f"ass={esc_ass}"
        vo_path = Path(args.voiceover_audio) if (args.voiceover_audio or "").strip() else None
        if vo_path is None and (args.voiceover_text or "").strip():
            import tts as _tts
            vo_path = _tts.synthesize_voiceover(args.voiceover_text, Path(work_tmp) / "vo.wav", voice=args.voice)
        use_vo = bool(vo_path and vo_path.is_file())
        if vo_path and not vo_path.is_file():
            raise FileNotFoundError(f"--voiceover-audio not found: {vo_path}")
        trim_pre, v_lbl, a_lbl = build_trim_preamble(keep_segments, target_fps, has_audio=source_has_audio)
        fade_out_st = max(0.1, final_dur - 0.22)
        if use_vo:
            vo_dur = 4.5
            try:
                vo_probe = json.loads(subprocess.check_output([
                    "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(vo_path),
                ], text=True, timeout=15))
                vo_dur = max(0.5, min(final_dur, float((vo_probe.get("format") or {}).get("duration") or 4.5)))
            except Exception:
                pass
            audio_tail = (
                f"{a_lbl}aresample=async=1:first_pts=0,"
                f"volume=0.28:enable='lte(t,{vo_dur:.2f})',"
                f"afade=t=in:st=0:d=0.05,afade=t=out:st={fade_out_st:.3f}:d=0.22,"
                f"dynaudnorm=f=150:g=15[bed];"
                f"[1:a]aresample=async=1:first_pts=0,volume=1.25[voa];"
                f"[bed][voa]amix=inputs=2:duration=first:normalize=0[a]"
            )
        else:
            audio_tail = (
                f"{a_lbl}aresample=async=1:first_pts=0,"
                f"afade=t=in:st=0:d=0.05,afade=t=out:st={fade_out_st:.3f}:d=0.22,"
                f"dynaudnorm=f=150:g=15[a]"
                if source_has_audio
                else f"{a_lbl}aresample=async=1:first_pts=0[a]"
            )
        if args.mode == "blur_card":
            fg_h = 1140
            crop_pre = f"{args.crop}," if explicit_crop else ""
            use_smart = False
            if not explicit_crop:
                prev_fallback = str(reframe_info.get("mode") or "")
                try:
                    import smart_reframe as _sr
                    if len(keep_segments) == 1:
                        sr_info = _sr.analyze_shots(src_path, args.start, args.dur, fg_w=1080, fg_h=fg_h)
                    else:
                        sr_info = _sr._fallback_wide(0.0, final_dur, "multi_keep_wide_fit")
                    if prev_fallback.startswith("wide_fit_fallback:") and sr_info.get("mode") == "wide_fit":
                        sr_info["mode"] = prev_fallback
                    reframe_info = sr_info
                    v_chain = _sr.build_blur_card_filtergraph(
                        reframe_info.get("shots") or [], v_lbl,
                        args.start, final_dur,
                        fg_w=1080, fg_h=fg_h, y_offset=-40,
                        ass_filter=ass_expr,
                    )
                    fc = f"{trim_pre}{v_chain}{audio_tail}"
                    use_smart = True
                except Exception:
                    use_smart = False
            if not use_smart:
                if explicit_crop:
                    reframe_info = {"mode": "blur_card_explicit_crop", "shots": []}
                fc = (
                    f"{trim_pre}"
                    f"{v_lbl}split=2[bg][fg];"
                    f"[bg]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
                    f"gblur=sigma=20,eq=brightness=-0.05:saturation=1.20,scale=1080:1920,setsar=1[bg2];"
                    f"[fg]{crop_pre}scale=1080:{fg_h}:force_original_aspect_ratio=decrease:flags=lanczos,setsar=1[fg2];"
                    f"[bg2][fg2]overlay=(W-w)/2:(H-h)/2-40,{ass_expr},setsar=1,format=yuv420p[v];"
                    f"{audio_tail}"
                )
        else:
            if not args.cam_crop:
                raise ValueError("--cam-crop is required for split_cam mode")
            top_h = max(320, min(1400, int(args.cam_height)))
            bot_h = 1920 - top_h
            seam_y = top_h - 3
            try:
                import smart_reframe as _sr
                top_cam_chain = _sr.build_top_cam_chain(args.cam_crop, top_h, in_lbl="[cam]", out_lbl="[topcam]")
            except Exception:
                top_cam_chain = f"[cam]{args.cam_crop},scale=1080:{top_h}:force_original_aspect_ratio=decrease:flags=lanczos,pad=1080:{top_h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1[topcam];"
            fc = (
                f"{trim_pre}"
                f"{v_lbl}split=2[cam][gp];"
                f"{top_cam_chain}"
                f"[gp]{args.crop},scale=1080:{bot_h}:force_original_aspect_ratio=increase:flags=lanczos,crop=1080:{bot_h},setsar=1[bot];"
                f"[topcam][bot]vstack=inputs=2,drawbox=x=0:y={seam_y}:w=1080:h=6:color=white@0.85:t=fill,"
                f"{ass_expr},setsar=1,format=yuv420p[v];"
                f"{audio_tail}"
            )

        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        ff_inputs = ["-i", str(src_path)] + (["-i", str(vo_path)] if use_vo else [])
        run([
            "ffmpeg", "-y", *ff_inputs,
            "-filter_complex", fc,
            "-map", "[v]", "-map", "[a]",
            "-fps_mode", "cfr", "-r", str(target_fps),
            "-c:v", "libx264", "-preset", x264_preset, "-crf", "18",
            "-maxrate", "10M", "-bufsize", "16M", "-threads", ff_threads, "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
            "-movflags", "+faststart", "-shortest",
            str(out_path),
        ])

    probe = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration,start_time,size,bit_rate:stream=codec_type,width,height,r_frame_rate,avg_frame_rate,start_time",
        "-of", "json", str(out_path),
    ], text=True))

    frames = []
    sample_ts = _qa_sample_timestamps(final_dur)
    for i, t in enumerate(sample_ts, 1):
        jpg = vdir / f"{out_path.stem}_f{i}.jpg"
        run(["ffmpeg", "-y", "-threads", "1", "-ss", f"{t:.2f}", "-i", str(out_path), "-frames:v", "1", "-q:v", "3", str(jpg)])
        frames.append(str(jpg))

    contact_sheet = ""
    if len(frames) == 9:
        sheet = vdir / f"{out_path.stem}_sheet.jpg"
        try:
            in_args: list[str] = []
            for fp in frames:
                in_args.extend(["-i", fp])
            sc_parts = ";".join(f"[{i}:v]scale=280:-2[t{i}]" for i in range(9))
            tile_in = "".join(f"[t{i}]" for i in range(9))
            fc_sheet = f"{sc_parts};{tile_in}xstack=inputs=9:layout=0_0|w0_0|w0+w1_0|0_h0|w0_h0|w0+w1_h0|0_h0+h3|w0_h0+h3|w0+w1_h0+h3"
            subprocess.run(
                ["ffmpeg", "-y", "-threads", "1", *in_args, "-filter_complex", fc_sheet, "-frames:v", "1", "-q:v", "4", str(sheet)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=30,
            )
            if sheet.is_file() and sheet.stat().st_size > 0:
                contact_sheet = str(sheet)
        except Exception:
            contact_sheet = ""

    thumb_path = ""
    if args.thumb_out:
        tp = Path(args.thumb_out)
        tp.parent.mkdir(parents=True, exist_ok=True)
        ts = min(max(0.1, float(args.thumb_at)), max(0.2, final_dur - 0.1))
        run(["ffmpeg", "-y", "-threads", "1", "-ss", f"{ts:.2f}", "-i", str(out_path), "-frames:v", "1", "-q:v", "2", str(tp)])
        thumb_path = str(tp)

    media_qa = run_media_qa(out_path, probe, expect_audio=source_has_audio)
    print(json.dumps({
        "out": str(out_path),
        "mode": args.mode,
        "reframe": reframe_info.get("mode", args.mode),
        "reframe_detector": reframe_info.get("detector", ""),
        "reframe_shots": len(reframe_info.get("shots") or []) if reframe_info else 1,
        "thumbnail": thumb_path,
        "target_fps": target_fps,
        "final_duration_sec": final_dur,
        "dead_air_segments": len(keep_segments),
        "platform_preset": args.platform_preset,
        "word_captions_count": len(words),
        "subs_missing": subs_missing,
        "probe": probe,
        "media_qa": media_qa,
        "verify_frames": frames,
        "contact_sheet": contact_sheet,
    }, indent=2))
    if args.strict_qa and not media_qa.get("ok"):
        sys.exit(2)


if __name__ == "__main__":
    main()
