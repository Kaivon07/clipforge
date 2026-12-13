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
  - Extracts 3 verification frames (start, middle, end) for visual QA before publishing.
"""

import argparse
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path


def resolve_fonts_dir(cli_dir: str) -> str:
    if cli_dir and Path(cli_dir).exists():
        return cli_dir
    for cand in ("/app/fonts", str(Path(__file__).resolve().parent / "fonts"), "/usr/share/fonts"):
        if Path(cand).exists():
            return cand
    return "/usr/share/fonts"


def _escape_ffmpeg_filter_path(path_val: str | Path) -> str:
    """Escape drive colons and backslashes for FFmpeg filter options (Windows + POSIX safe)."""
    return str(path_val).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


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


def clean_ascii(text: str) -> str:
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
    return "".join(ch for ch in text if 32 <= ord(ch) <= 126).strip()


def ass_time(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    cs = int(round((t - int(t)) * 100))
    if cs >= 100:
        s += 1
        cs -= 100
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def extract_json3_words(json3_path: Path, clip_start: float, clip_dur: float, subs_offset: float = 0.0) -> list[dict]:
    """Extract word-level timestamps in [subs_offset + clip_start, subs_offset + clip_start + clip_dur]."""
    data = json.loads(json3_path.read_text(encoding="utf-8", errors="ignore"))
    events = data.get("events", [])
    start_ms = (subs_offset + clip_start) * 1000.0
    end_ms = (subs_offset + clip_start + clip_dur) * 1000.0
    raw_words = []

    for ev in events:
        t0 = ev.get("tStartMs")
        segs = ev.get("segs")
        if t0 is None or not segs:
            continue
        for seg in segs:
            txt = clean_ascii(seg.get("utf8", "").replace("\n", " "))
            txt = txt.replace(">>", " ").strip()
            if not txt or (txt.startswith("[") and txt.endswith("]")):
                continue
            w_start_ms = t0 + (seg.get("tOffsetMs") or 0)
            if w_start_ms < start_ms - 120 or w_start_ms >= end_ms:
                continue
            parts = [p for p in txt.split(" ") if p]
            for idx, part in enumerate(parts):
                raw_words.append({
                    "word": part,
                    "start": max(0.0, (w_start_ms - start_ms) / 1000.0 + idx * 0.08),
                })

    if not raw_words:
        return []

    raw_words.sort(key=lambda w: w["start"])
    for i, w in enumerate(raw_words):
        nxt = raw_words[i + 1]["start"] if i + 1 < len(raw_words) else min(clip_dur, w["start"] + 0.45)
        w["end"] = max(w["start"] + 0.14, min(clip_dur, nxt))
    return raw_words


def build_word_caption_events(words: list[dict], y_pos: int = 1480) -> list[str]:
    """Group into 2-3 word chunks and highlight the active spoken word in bright yellow."""
    events = []
    i = 0
    while i < len(words):
        chunk = words[i : i + 3]
        if sum(len(x["word"]) for x in chunk) > 16 and len(chunk) > 2:
            chunk = chunk[:2]
        i += len(chunk)

        for active_idx, active_word in enumerate(chunk):
            st = ass_time(active_word["start"])
            en = ass_time(active_word["end"])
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
) -> None:
    ev = []
    h1 = clean_ascii(hook1)
    h2 = clean_ascii(hook2)
    bottom = clean_ascii(cta)

    hook_y = 220 if mode == "blur_card" else 170
    if h1 and h2 and h1.lower() != h2.lower():
        ev.append(f"Dialogue: 2,0:00:00.00,0:00:01.70,HookText,,0,0,0,,{{\\an5\\pos(540,{hook_y})}}{h1}")
        ev.append(f"Dialogue: 2,0:00:01.70,{ass_time(min(dur, 3.6))},HookText,,0,0,0,,{{\\an5\\pos(540,{hook_y})}}{h2}")
    elif h1:
        ev.append(f"Dialogue: 2,0:00:00.00,{ass_time(min(dur, 3.4))},HookText,,0,0,0,,{{\\an5\\pos(540,{hook_y})}}{h1}")

    if words:
        cap_y = 1530 if mode == "blur_card" else 1480
        ev.extend(build_word_caption_events(words, y_pos=cap_y))

    if bottom:
        st = ass_time(max(0.0, dur - 2.6))
        en = ass_time(dur)
        ev.append(f"Dialogue: 2,{st},{en},SubHint,,0,0,0,,{{\\an5\\pos(540,1610)}}{bottom}")

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: HookText,{hook_font},54,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,6,3,5,40,40,0,1
Style: WordCap,{cap_font},64,&H00FFFFFF,&H000000FF,&H00000000,&H90000000,1,0,0,0,100,100,0,0,1,7,3,5,40,40,0,1
Style: SubHint,{hook_font},38,&H00E8E8E8,&H000000FF,&H00000000,&H90000000,1,0,0,0,100,100,0,0,1,4,2,5,40,40,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ass_path.write_text(header + "\n".join(ev) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description="Render 1080x1920 CFR Short/Reel with dynamic word captions")
    ap.add_argument("--src", required=True, help="Input video file path")
    ap.add_argument("--start", type=float, required=True, help="Clip start time inside --src (seconds)")
    ap.add_argument("--dur", type=float, default=20.0, help="Target clip length in seconds")
    ap.add_argument("--fps", type=int, default=0, help="Target FPS (0 = preserve native 30 or 60fps)")
    ap.add_argument("--mode", choices=["blur_card", "split_cam"], default="blur_card")
    ap.add_argument("--cam-height", type=int, default=760, help="Top panel height for split_cam (e.g. 760 gaming, 960 podcast)")
    ap.add_argument("--crop", default="crop=iw*0.78:ih*0.94:iw*0.11:ih*0.03", help="Main/bottom content FFmpeg crop filter")
    ap.add_argument("--cam-crop", default="", help="Top panel FFmpeg crop filter (required for split_cam)")
    ap.add_argument("--hook1", required=True, help="Pure ASCII 0-1.7s hook headline")
    ap.add_argument("--hook2", default="", help="Optional second beat 1.7-3.6s hook headline")
    ap.add_argument("--cta", default="", help="Optional closing prompt (leave empty to avoid static CTA bars)")
    ap.add_argument("--subs-json", default="", help="Optional YouTube .en.json3 path for dynamic spoken captions")
    ap.add_argument("--subs-offset", type=float, default=0.0, help="Original start second if trimmed with --download-sections")
    ap.add_argument("--fonts-dir", default=os.getenv("CLIPFORGE_FONTS_DIR", ""), help="Directory containing fonts")
    ap.add_argument("--hook-font", default="Poppins", help="Font name for opening hook")
    ap.add_argument("--cap-font", default="Poppins", help="Font name for word captions")
    ap.add_argument("--out", required=True, help="Output MP4 path")
    ap.add_argument("--verify-dir", default=str(Path(tempfile.gettempdir()) / "clipforge_verify"), help="Directory for 3 verification frames")
    args = ap.parse_args()

    src_path = Path(args.src)
    target_fps = args.fps if args.fps > 0 else detect_source_fps(src_path)
    fonts_dir = resolve_fonts_dir(args.fonts_dir)

    work = Path(tempfile.gettempdir()) / "clipforge_work"
    work.mkdir(parents=True, exist_ok=True)
    vdir = Path(args.verify_dir)
    vdir.mkdir(parents=True, exist_ok=True)

    ass = work / "sub.ass"
    words = []
    if args.subs_json:
        sp = Path(args.subs_json)
        if sp.exists():
            words = extract_json3_words(sp, args.start, args.dur, args.subs_offset)

    write_ass(
        ass,
        args.hook1,
        args.hook2,
        args.cta,
        args.dur,
        words,
        args.mode,
        hook_font=args.hook_font,
        cap_font=args.cap_font,
    )

    esc_ass = _escape_ffmpeg_filter_path(ass)
    esc_fonts = _escape_ffmpeg_filter_path(fonts_dir)
    trim_v = f"trim=start={args.start:.3f}:duration={args.dur:.3f},setpts=PTS-STARTPTS,fps={target_fps}"
    if args.mode == "blur_card":
        fg_h = 1140
        y_pos = (1920 - fg_h) // 2 - 40
        fc = (
            f"[0:v]{trim_v},{args.crop},split=2[bg][fg];"
            f"[bg]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
            f"gblur=sigma=20,eq=brightness=-0.05:saturation=1.20,scale=1080:1920,setsar=1[bg2];"
            f"[fg]scale=1080:{fg_h}:force_original_aspect_ratio=increase:flags=lanczos,crop=1080:{fg_h},setsar=1[fg2];"
            f"[bg2][fg2]overlay=0:{y_pos},ass='{esc_ass}':fontsdir='{esc_fonts}',setsar=1,format=yuv420p[v];"
            f"[0:a]atrim=start={args.start:.3f}:duration={args.dur:.3f},asetpts=PTS-STARTPTS,"
            f"aresample=async=1:first_pts=0,afade=t=in:st=0:d=0.04,afade=t=out:st={max(0.1, args.dur - 0.08):.3f}:d=0.08,"
            f"dynaudnorm=f=150:g=15[a]"
        )
    else:
        if not args.cam_crop:
            raise ValueError("--cam-crop is required for split_cam mode")
        top_h = max(320, min(1400, int(args.cam_height)))
        bot_h = 1920 - top_h
        seam_y = top_h - 3
        fc = (
            f"[0:v]{trim_v},split=2[cam][gp];"
            f"[cam]{args.cam_crop},scale=1080:{top_h}:force_original_aspect_ratio=increase:flags=lanczos,crop=1080:{top_h},setsar=1[topcam];"
            f"[gp]{args.crop},scale=1080:{bot_h}:force_original_aspect_ratio=increase:flags=lanczos,crop=1080:{bot_h},setsar=1[bot];"
            f"[topcam][bot]vstack=inputs=2,drawbox=x=0:y={seam_y}:w=1080:h=6:color=white@0.85:t=fill,"
            f"ass='{esc_ass}':fontsdir='{esc_fonts}',setsar=1,format=yuv420p[v];"
            f"[0:a]atrim=start={args.start:.3f}:duration={args.dur:.3f},asetpts=PTS-STARTPTS,"
            f"aresample=async=1:first_pts=0,afade=t=in:st=0:d=0.04,afade=t=out:st={max(0.1, args.dur - 0.08):.3f}:d=0.08,"
            f"dynaudnorm=f=150:g=15[a]"
        )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    run([
        "ffmpeg", "-y", "-i", str(src_path),
        "-filter_complex", fc,
        "-map", "[v]", "-map", "[a]",
        "-fps_mode", "cfr", "-r", str(target_fps),
        "-c:v", "libx264", "-preset", "fast", "-crf", "18",
        "-maxrate", "10M", "-bufsize", "16M", "-threads", "1", "-pix_fmt", "yuv420p",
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
    for i, t in enumerate([0.8, args.dur * 0.50, max(0.8, args.dur - 0.8)], 1):
        jpg = vdir / f"{out_path.stem}_f{i}.jpg"
        run(["ffmpeg", "-y", "-threads", "1", "-ss", f"{t:.2f}", "-i", str(out_path), "-frames:v", "1", "-q:v", "3", str(jpg)])
        frames.append(str(jpg))

    print(json.dumps({
        "out": str(out_path),
        "target_fps": target_fps,
        "word_captions_count": len(words),
        "probe": probe,
        "verify_frames": frames,
    }, indent=2))


if __name__ == "__main__":
    main()
