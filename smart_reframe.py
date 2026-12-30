#!/usr/bin/env python3
"""
Face-aware, camera-cut-aware dynamic vertical reframing for ClipForge blur_card mode.

Uses OpenCV (cv2 + built-in Haar frontal/profile cascades) when available — automatically
re-invoking .venv/bin/python (Unix) or .venv\\Scripts\\python.exe (Windows) if system python lacks cv2.

Per camera shot (quality-first, zero stretching — aspect ratio is always preserved):
  - Single clear face at >=720p that fits safely inside a native 9:16 strip (608x1080 on 1080p) ->
    full-bleed `face_crop_full` (1080x1920, ZERO blur bars, exact 9:16 aspect ratio).
  - Clean 2-speaker wide shot at >=720p (one speaker on left half, one on right half) ->
    full-bleed stacked 50/50 `split_2shot` (1080x960 top + 1080x960 bottom using exact 9:8 crops,
    ZERO blur bars, ZERO stretching, ~1.12x upscale).
  - Single face slightly too close/wide for tight 9:16 (or <720p source) ->
    `face_crop` card (1080x1140) over blurred 9:16 background (minimal blur, unclipped face).
  - Wide 3+ person shot / drifting speaker / no confident face ->
    full-width 16:9 `wide_fit` over blurred 9:16 background so everyone stays visible.

Set CLIPFORGE_FULL_BLEED=0 to force blur-card framing on all shots.

Fallback (no OpenCV or read error): single full-width 16:9 fit over blurred 9:16 bg.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

_SAFE_CROP_CHARS_RE = re.compile(r"^[0-9A-Za-z_.*+/() -]+$")
_SAFE_CROP_ATOM_RE = re.compile(r"^(?:\d+(?:\.\d+)?|\.\d+|iw|ih|w|h|in_w|in_h)$")


def _is_safe_crop_expr(expr: str) -> bool:
    s = str(expr or "").strip()
    if not s:
        return True
    if not s.startswith("crop=") or s.count("=") != 1:
        return False
    body = s[len("crop="):]
    if any(ch in body for ch in (",", ";", "[", "]", "'", '"', "`", "\n", "\r", "\\", "$")):
        return False
    parts = body.split(":")
    if len(parts) not in (2, 4):
        return False
    for part in parts:
        compact = re.sub(r"\s+", "", part)
        if not compact or not _SAFE_CROP_CHARS_RE.match(compact):
            return False
        if "**" in compact or compact.startswith("-") or re.search(r"/0(?:\.0+)?(?![\d.])", compact):
            return False
        depth = 0
        for ch in compact:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    return False
        if depth != 0:
            return False
        atoms = [tok for tok in re.split(r"[+\-*/()]+", compact) if tok]
        if not atoms or not all(_SAFE_CROP_ATOM_RE.match(tok) for tok in atoms):
            return False
    return True


def _delegate_python_candidates() -> list[str]:
    """Resolve optional OpenCV interpreter relative to this module (never untrusted CWD)."""
    cands: list[str] = []
    env_py = os.getenv("CLIPFORGE_CV_PYTHON", "").strip()
    if env_py:
        ep = Path(env_py)
        if ep.is_absolute():
            cands.append(str(ep))
    repo_root = Path(__file__).resolve().parent
    cands.extend([
        str(repo_root / ".venv" / "bin" / "python"),
        str(repo_root / ".venv" / "Scripts" / "python.exe"),
    ])
    if os.name != "nt":
        cands.append("/app/.venv/bin/python")
    return cands


def _reframe_timeout_sec() -> int:
    try:
        return max(30, min(600, int(os.getenv("CLIPFORGE_REFRAME_TIMEOUT", "120") or "120")))
    except ValueError:
        return 120


def _sanitize_shots_payload(data: dict, start: float, dur: float) -> dict | None:
    raw_shots = data.get("shots")
    if not isinstance(raw_shots, list) or not raw_shots:
        return None
    clean_shots: list[dict] = []
    for sh in raw_shots:
        if not isinstance(sh, dict):
            continue
        try:
            s_t = float(sh.get("start", start))
            e_t = float(sh.get("end", start + dur))
            d_t = float(sh.get("dur", max(0.0, e_t - s_t)))
        except (TypeError, ValueError):
            continue
        layout = str(sh.get("layout") or "wide_fit")
        crop_expr = str(sh.get("crop") or "").strip()
        crop2_expr = str(sh.get("crop2") or "").strip()
        if layout == "split_2shot" and crop_expr and crop2_expr and _is_safe_crop_expr(crop_expr) and _is_safe_crop_expr(crop2_expr):
            clean_layout = "split_2shot"
            clean_crop = crop_expr
            clean_crop2 = crop2_expr
        elif layout in ("face_crop", "face_crop_full") and crop_expr and _is_safe_crop_expr(crop_expr):
            clean_layout = layout
            clean_crop = crop_expr
            clean_crop2 = ""
        else:
            clean_layout = "wide_fit"
            clean_crop = ""
            clean_crop2 = ""
        try:
            faces_seen = int(sh.get("faces_seen") or 0)
        except (TypeError, ValueError):
            faces_seen = 0
        item = {
            "start": round(s_t, 3),
            "end": round(e_t, 3),
            "dur": round(max(0.0, d_t), 3),
            "layout": clean_layout,
            "crop": clean_crop,
            "faces_seen": faces_seen,
        }
        if clean_crop2:
            item["crop2"] = clean_crop2
        clean_shots.append(item)
    if not clean_shots:
        return None
    return {
        "mode": str(data.get("mode") or "wide_fit"),
        "analyzer": str(data.get("analyzer") or "delegated_cv2"),
        "shots": clean_shots,
    }


def _fallback_wide(start: float, dur: float, reason: str = "fallback") -> dict:
    return {
        "mode": "wide_fit",
        "analyzer": reason,
        "shots": [
            {
                "start": round(float(start), 3),
                "end": round(float(start + dur), 3),
                "dur": round(float(dur), 3),
                "layout": "wide_fit",
                "crop": "",
                "faces_seen": 0,
            }
        ],
    }


def _dedup_boxes(boxes: list[tuple[int, int, int, int]]) -> list[tuple[int, int, int, int]]:
    """Merge overlapping frontal/profile face detections on the same person."""
    kept: list[tuple[int, int, int, int]] = []
    for x, y, w, h in sorted(boxes, key=lambda b: b[2] * b[3], reverse=True):
        cx, cy = x + w / 2.0, y + h / 2.0
        dup = False
        for kx, ky, kw, kh in kept:
            kcx, kcy = kx + kw / 2.0, ky + kh / 2.0
            if abs(cx - kcx) < max(w, kw) * 0.55 and abs(cy - kcy) < max(h, kh) * 0.55:
                dup = True
                break
        if not dup:
            kept.append((x, y, w, h))
    return kept


def _merge_short_shots(shots: list[dict], min_shot_dur: float = 0.9, max_shots: int = 10) -> list[dict]:
    if len(shots) <= 1:
        return shots
    merged = [dict(s) for s in shots]
    changed = True
    while changed and len(merged) > 1:
        changed = False
        for i, s in enumerate(merged):
            if (s["end"] - s["start"]) < min_shot_dur:
                if i == 0:
                    merged[1]["start"] = s["start"]
                    merged[1]["samples"] = s["samples"] + merged[1]["samples"]
                    merged.pop(0)
                else:
                    merged[i - 1]["end"] = s["end"]
                    merged[i - 1]["samples"] = merged[i - 1]["samples"] + s["samples"]
                    merged.pop(i)
                changed = True
                break
    while len(merged) > max_shots:
        idx = min(range(len(merged)), key=lambda i: merged[i]["end"] - merged[i]["start"])
        if idx == 0:
            merged[1]["start"] = merged[0]["start"]
            merged[1]["samples"] = merged[0]["samples"] + merged[1]["samples"]
            merged.pop(0)
        else:
            merged[idx - 1]["end"] = merged[idx]["end"]
            merged[idx - 1]["samples"] = merged[idx - 1]["samples"] + merged[idx]["samples"]
            merged.pop(idx)
    return merged


def _try_split_2shot(
    frames_with_faces: list[list[tuple[float, float, float, float]]],
    iw: int,
    ih: int,
) -> dict | None:
    """Build a zero-stretch 50/50 stacked 1080x1920 crop for clean left/right 2-speaker wide shots."""
    two_face = [f for f in frames_with_faces if len(f) == 2]
    if not two_face or len(two_face) < max(1, int(len(frames_with_faces) * 0.55)):
        return None
    # Reject shots where 3+ faces appear frequently
    if sum(1 for f in frames_with_faces if len(f) >= 3) > max(0, int(len(frames_with_faces) * 0.2)):
        return None

    left_boxes: list[tuple[float, float, float, float]] = []
    right_boxes: list[tuple[float, float, float, float]] = []
    mid_x = iw * 0.5
    for f in two_face:
        a, b = sorted(f, key=lambda bx: bx[0] + bx[2] / 2.0)
        acx = a[0] + a[2] / 2.0
        bcx = b[0] + b[2] / 2.0
        # Require clean left/right separation so neither panel chops the other speaker.
        if acx >= mid_x or bcx <= mid_x or (bcx - acx) < iw * 0.28:
            return None
        left_boxes.append(a)
        right_boxes.append(b)

    # Target panel is 1080x960 (aspect = 9/8 = 1.125) — exact crop, ZERO stretching!
    panel_aspect = 1080.0 / 960.0
    pw = min((iw // 2 // 2) * 2, int(ih * panel_aspect // 2) * 2)
    ph = int(round(pw / panel_aspect) // 2) * 2
    if pw < 360 or ph < 320 or ph > ih:
        return None

    def _panel_crop(boxes: list[tuple[float, float, float, float]], x_min: int, x_max: int) -> str | None:
        cxs = sorted(bx + bw / 2.0 for bx, _, bw, _ in boxes)
        cys = sorted(by + bh / 2.0 for _, by, _, bh in boxes)
        med_cx = cxs[len(cxs) // 2]
        med_cy = cys[len(cys) // 2]
        max_fw = max(bw for _, _, bw, _ in boxes)
        if max_fw * 1.65 > pw:
            return None
        cx0 = int(round(med_cx - pw / 2.0))
        cx0 = max(x_min, min(x_max - pw, cx0))
        cx0 = (cx0 // 2) * 2
        cy0 = int(round(med_cy - ph * 0.40))
        cy0 = max(0, min(ih - ph, cy0))
        cy0 = (cy0 // 2) * 2
        pad = pw * 0.04
        if min(bx for bx, _, _, _ in boxes) < cx0 + pad or max(bx + bw for bx, _, bw, _ in boxes) > cx0 + pw - pad:
            return None
        return f"crop={pw}:{ph}:{cx0}:{cy0}"

    half = (iw // 2 // 2) * 2
    c_left = _panel_crop(left_boxes, 0, half)
    c_right = _panel_crop(right_boxes, half, iw)
    if not (c_left and c_right):
        return None

    return {
        "layout": "split_2shot",
        "crop": c_left,
        "crop2": c_right,
        "faces_seen": 2,
    }


def _try_face_crop_box(
    frames_with_faces: list[list[tuple[float, float, float, float]]],
    iw: int,
    ih: int,
    *,
    target_w: int,
    target_h: int,
    fw_mult: float,
    layout_name: str,
) -> dict | None:
    crop_w = min(iw, int((ih * target_w / target_h) // 2) * 2)
    if crop_w >= int(iw * 0.96) or crop_w < 240:
        return None
    all_lefts: list[float] = []
    all_rights: list[float] = []
    centers: list[float] = []
    max_fw = 0.0
    max_faces = 0
    for f in frames_with_faces:
        max_faces = max(max_faces, len(f))
        primary = max(f, key=lambda b: b[2] * b[3])
        px, _, pw, _ = primary
        centers.append(px + pw / 2.0)
        max_fw = max(max_fw, pw)
        for bx, _, bw, _ in f:
            all_lefts.append(bx)
            all_rights.append(bx + bw)
    centers.sort()
    med_cx = centers[len(centers) // 2]
    if max_fw * fw_mult > crop_w:
        return None
    crop_x = int(round(med_cx - crop_w / 2.0))
    crop_x = max(0, min(iw - crop_w, crop_x))
    crop_x = (crop_x // 2) * 2
    pad = crop_w * 0.04
    if min(all_lefts) < (crop_x + pad) or max(all_rights) > (crop_x + crop_w - pad):
        return None
    return {
        "layout": layout_name,
        "crop": f"crop={crop_w}:{ih}:{crop_x}:0",
        "faces_seen": max_faces,
    }


def _classify_shot(
    samples: list[list[tuple[float, float, float, float]]],
    iw: int,
    ih: int,
    fg_w: int = 1080,
    fg_h: int = 1140,
) -> dict:
    """Choose best zero-stretch layout:
    1) full-bleed 9:16 `face_crop_full` (no blur) when single face fits cleanly at >=720p
    2) full-bleed 50/50 `split_2shot` (no blur) for clean left/right 2-speaker wide shots at >=720p
    3) `face_crop` card (1080x1140 over blur) when single speaker is slightly too close/moving for 9:16
    4) `wide_fit` (full 16:9 over blur) for wide 3+ person shots, drifting speakers, or no faces
    """
    if not samples or iw <= 0 or ih <= 0:
        return {"layout": "wide_fit", "crop": "", "faces_seen": 0}

    frames_with_faces = [f for f in samples if f]
    if len(frames_with_faces) < max(1, int(len(samples) * 0.45)):
        return {"layout": "wide_fit", "crop": "", "faces_seen": 0}

    allow_full_bleed = (
        ih >= 720
        and os.getenv("CLIPFORGE_FULL_BLEED", "1").strip().lower() not in ("0", "false", "no", "off")
    )

    # Check if any frame has 2+ spread faces
    has_wide_multi = any(
        len(f) >= 2 and (max(x + w for x, _, w, _ in f) - min(x for x, _, _, _ in f)) >= iw * 0.38
        for f in frames_with_faces
    )
    if has_wide_multi:
        if allow_full_bleed:
            split = _try_split_2shot(frames_with_faces, iw, ih)
            if split is not None:
                return split
        max_f = max(len(f) for f in frames_with_faces)
        return {"layout": "wide_fit", "crop": "", "faces_seen": max_f}

    # Priority 1: native full-bleed 9:16 (608x1080 on 1080p -> 1080x1920, ZERO blur, ZERO stretch)
    if allow_full_bleed:
        full_9x16 = _try_face_crop_box(
            frames_with_faces, iw, ih,
            target_w=1080, target_h=1920, fw_mult=1.85, layout_name="face_crop_full",
        )
        if full_9x16 is not None:
            return full_9x16

    # Priority 2: wider centered face_crop card over blur (no face slicing, gentle blur)
    card = _try_face_crop_box(
        frames_with_faces, iw, ih,
        target_w=fg_w, target_h=fg_h, fw_mult=2.1, layout_name="face_crop",
    )
    if card is not None:
        return card

    max_faces = max(len(f) for f in frames_with_faces)
    return {"layout": "wide_fit", "crop": "", "faces_seen": max_faces}


def _find_yunet_model_path() -> str:
    """Return optional local OpenCV YuNet ONNX model path (zero downloads, falls back cleanly to Haar)."""
    env_m = os.getenv("CLIPFORGE_YUNET_MODEL", "").strip()
    if env_m and Path(env_m).is_file():
        return env_m
    bundled = Path(__file__).resolve().parent / "models" / "face_detection_yunet_2023mar.onnx"
    return str(bundled) if bundled.is_file() else ""


def _detect_faces_frame(small, cv2, front_casc, prof_casc, yunet=None) -> list[tuple[int, int, int, int]]:
    sh, sw = small.shape[:2]
    if yunet is not None:
        try:
            yunet.setInputSize((sw, sh))
            _, faces = yunet.detect(small)
            if faces is not None and len(faces) > 0:
                return [
                    (int(max(0, f[0])), int(max(0, f[1])), int(max(1, f[2])), int(max(1, f[3])))
                    for f in faces
                    if len(f) >= 15 and float(f[14]) >= 0.55
                ]
            return []
        except Exception:
            pass
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    min_sz = max(22, int(sh * 0.055))
    raw_boxes: list[tuple[int, int, int, int]] = []
    for x, y, w, h in front_casc.detectMultiScale(gray, scaleFactor=1.12, minNeighbors=5, minSize=(min_sz, min_sz)):
        raw_boxes.append((int(x), int(y), int(w), int(h)))
    if not raw_boxes and prof_casc is not None and not prof_casc.empty():
        for x, y, w, h in prof_casc.detectMultiScale(gray, scaleFactor=1.12, minNeighbors=5, minSize=(min_sz, min_sz)):
            raw_boxes.append((int(x), int(y), int(w), int(h)))
        flipped = cv2.flip(gray, 1)
        for x, y, w, h in prof_casc.detectMultiScale(flipped, scaleFactor=1.12, minNeighbors=5, minSize=(min_sz, min_sz)):
            raw_boxes.append((int(sw - x - w), int(y), int(w), int(h)))
    return raw_boxes


def _analyze_with_cv2(src_path: str, start: float, dur: float, fg_w: int = 1080, fg_h: int = 1140) -> dict:
    import cv2  # type: ignore[import-not-found]
    import numpy as np  # type: ignore[import-not-found]

    cap = cv2.VideoCapture(src_path)
    if not cap.isOpened():
        return _fallback_wide(start, dur, "cv2_open_failed")
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        iw = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        ih = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if iw <= 0 or ih <= 0:
            return _fallback_wide(start, dur, "cv2_bad_dims")

        casc_dir = Path(cv2.data.haarcascades)
        front_casc = cv2.CascadeClassifier(str(casc_dir / "haarcascade_frontalface_default.xml"))
        prof_casc = cv2.CascadeClassifier(str(casc_dir / "haarcascade_profileface.xml"))
        yunet = None
        yunet_path = _find_yunet_model_path()
        if yunet_path and hasattr(cv2, "FaceDetectorYN"):
            try:
                yunet = cv2.FaceDetectorYN.create(yunet_path, "", (320, 320), 0.55, 0.3, 5000)
            except Exception:
                yunet = None
        detector_label = "yunet" if yunet is not None else "haar"
        if yunet is None and front_casc.empty():
            return _fallback_wide(start, dur, "cv2_missing_cascade")

        step_s = 0.5  # 2 fps sampling: fast (<1.5s for 30s clip) and catches every wide shot
        t = float(start)
        end = float(start + dur)
        records: list[dict] = []
        prev_hist = None

        while t < end:
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, t * 1000.0))
            ok, frame = cap.read()
            if not ok or frame is None:
                t += step_s
                continue

            scale = min(1.0, 640.0 / float(iw))
            small = cv2.resize(frame, (max(1, int(iw * scale)), max(1, int(ih * scale)))) if scale < 1.0 else frame
            sh, sw = small.shape[:2]

            hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
            hist = cv2.calcHist([hsv], [0, 1], None, [30, 32], [0, 180, 0, 256])
            cv2.normalize(hist, hist, 0, 1, cv2.NORM_MINMAX)
            is_cut = False
            if prev_hist is not None:
                dist = float(cv2.compareHist(prev_hist, hist, cv2.HISTCMP_BHATTACHARYYA))
                if dist > 0.38:
                    is_cut = True
            prev_hist = hist

            raw_boxes = _detect_faces_frame(small, cv2, front_casc, prof_casc, yunet=yunet)
            boxes = _dedup_boxes(raw_boxes)
            scaled_boxes = [(x / scale, y / scale, w / scale, h / scale) for x, y, w, h in boxes]
            records.append({"t": round(t, 3), "cut": is_cut, "boxes": scaled_boxes})
            t += step_s

        if not records:
            return _fallback_wide(start, dur, "cv2_no_frames")

        shots_raw: list[dict] = [{"start": float(start), "end": float(start), "samples": []}]
        for rec in records:
            if rec["cut"] and shots_raw[-1]["samples"]:
                shots_raw[-1]["end"] = rec["t"]
                shots_raw.append({"start": rec["t"], "end": rec["t"], "samples": []})
            shots_raw[-1]["samples"].append(rec["boxes"])
            shots_raw[-1]["end"] = min(end, rec["t"] + step_s)
        shots_raw[-1]["end"] = end

        merged = _merge_short_shots(shots_raw, min_shot_dur=0.9, max_shots=10)
        out_shots: list[dict] = []
        for s in merged:
            info = _classify_shot(s["samples"], iw, ih, fg_w=fg_w, fg_h=fg_h)
            entry = {
                "start": round(float(s["start"]), 3),
                "end": round(float(s["end"]), 3),
                "dur": round(max(0.2, float(s["end"] - s["start"])), 3),
                **info,
            }
            # Coalesce consecutive identical layouts so FFmpeg filtergraph stays minimal
            if (
                out_shots
                and out_shots[-1]["layout"] == entry["layout"]
                and out_shots[-1]["crop"] == entry["crop"]
                and out_shots[-1].get("crop2", "") == entry.get("crop2", "")
            ):
                out_shots[-1]["end"] = entry["end"]
                out_shots[-1]["dur"] = round(out_shots[-1]["end"] - out_shots[-1]["start"], 3)
                out_shots[-1]["faces_seen"] = max(out_shots[-1]["faces_seen"], entry["faces_seen"])
            else:
                out_shots.append(entry)

        # Avoid unnecessary exact floating point drift vs source duration
        if out_shots:
            out_shots[0]["start"] = round(float(start), 3)
            out_shots[-1]["end"] = round(float(end), 3)
            for s in out_shots:
                s["dur"] = round(max(0.2, s["end"] - s["start"]), 3)

        mode_summary = (
            "mixed_auto"
            if len({s["layout"] for s in out_shots}) > 1
            else (out_shots[0]["layout"] if out_shots else "wide_fit")
        )
        return {"mode": mode_summary, "analyzer": f"opencv_{detector_label}", "detector": detector_label, "fps_src": round(fps, 2), "dims": [iw, ih], "shots": out_shots}
    except Exception as exc:
        return _fallback_wide(start, dur, f"cv2_error:{type(exc).__name__}")
    finally:
        cap.release()


def analyze_shots(
    src_path: str | Path,
    start: float,
    dur: float,
    *,
    fg_w: int = 1080,
    fg_h: int = 1140,
) -> dict:
    """Analyze shots & framing; automatically delegates to .venv/bin/python if current Python lacks cv2."""
    if os.getenv("CLIPFORGE_SMART_REFRAME", "auto").strip().lower() in ("0", "false", "no", "off"):
        return _fallback_wide(start, dur, "disabled")
    try:
        import cv2  # noqa: F401
        return _analyze_with_cv2(str(src_path), float(start), float(dur), fg_w=fg_w, fg_h=fg_h)
    except Exception:
        pass

    cands = _delegate_python_candidates()
    cur_exe = os.path.abspath(sys.executable)
    for py in cands:
        pp = Path(py)
        # Compare abspath (NOT resolve()): venv pythons are symlinks to the same base binary
        if not pp.is_file() or os.path.abspath(str(pp)) == cur_exe:
            continue
        try:
            proc = subprocess.run(
                [
                    str(pp), str(Path(__file__).resolve()),
                    "--src", str(src_path),
                    "--start", str(start),
                    "--dur", str(dur),
                    "--fg-w", str(fg_w),
                    "--fg-h", str(fg_h),
                ],
                capture_output=True, text=True, timeout=_reframe_timeout_sec(),
            )
            if proc.returncode == 0 and (proc.stdout or "").strip():
                data = json.loads(proc.stdout.strip().splitlines()[-1])
                if isinstance(data, dict):
                    sanitized = _sanitize_shots_payload(data, float(start), float(dur))
                    if sanitized is not None:
                        return sanitized
        except Exception:
            continue
    return _fallback_wide(start, dur, "no_cv2_wide_fallback")


def _single_blur_card_chain(
    in_lbl: str,
    out_lbl: str,
    layout: str,
    crop_expr: str,
    *,
    crop2_expr: str = "",
    fg_w: int = 1080,
    fg_h: int = 1140,
    y_offset: int = -40,
    idx: int = 0,
) -> str:
    """Build one shot's 1080x1920 video filter chain (full-bleed zero-stretch when safe, blur fallback otherwise)."""
    bg_l = f"[bg_{idx}]"
    fg_l = f"[fg_{idx}]"
    bg2_l = f"[bg2_{idx}]"
    fg2_l = f"[fg2_{idx}]"
    if layout == "face_crop_full" and crop_expr:
        return (
            f"{in_lbl}{crop_expr},"
            f"scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop=1080:1920,setsar=1{out_lbl};"
        )
    if layout == "split_2shot" and crop_expr and crop2_expr:
        top_l = f"[s2t_{idx}]"
        bot_l = f"[s2b_{idx}]"
        top2_l = f"[s2t2_{idx}]"
        bot2_l = f"[s2b2_{idx}]"
        return (
            f"{in_lbl}split=2{top_l}{bot_l};"
            f"{top_l}{crop_expr},scale=1080:960:force_original_aspect_ratio=increase:flags=lanczos,crop=1080:960,setsar=1{top2_l};"
            f"{bot_l}{crop2_expr},scale=1080:960:force_original_aspect_ratio=increase:flags=lanczos,crop=1080:960,setsar=1{bot2_l};"
            f"{top2_l}{bot2_l}vstack=inputs=2,setsar=1{out_lbl};"
        )
    if layout == "face_crop" and crop_expr:
        y_pos = (1920 - fg_h) // 2 + y_offset
        return (
            f"{in_lbl}split=2{bg_l}{fg_l};"
            f"{bg_l}scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
            f"gblur=sigma=20,eq=brightness=-0.05:saturation=1.20,scale=1080:1920,setsar=1{bg2_l};"
            f"{fg_l}{crop_expr},scale={fg_w}:{fg_h}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={fg_w}:{fg_h},setsar=1{fg2_l};"
            f"{bg2_l}{fg2_l}overlay=(W-w)/2:{y_pos},setsar=1{out_lbl};"
        )
    # Full-width 16:9 fit inside 1080x1920 (keeps BOTH host & guest / full scene 100% visible)
    y_expr = f"(H-h)/2{y_offset:+d}"
    return (
        f"{in_lbl}split=2{bg_l}{fg_l};"
        f"{bg_l}scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
        f"gblur=sigma=20,eq=brightness=-0.05:saturation=1.20,scale=1080:1920,setsar=1{bg2_l};"
        f"{fg_l}scale=1080:{fg_h}:force_original_aspect_ratio=decrease:flags=lanczos,setsar=1{fg2_l};"
        f"{bg2_l}{fg2_l}overlay=(W-w)/2:{y_expr},setsar=1{out_lbl};"
    )


def build_blur_card_filtergraph(
    shots: list[dict],
    v_lbl: str,
    base_start: float,
    total_dur: float,
    *,
    fg_w: int = 1080,
    fg_h: int = 1140,
    y_offset: int = -40,
    ass_filter: str = "",
) -> str:
    """Build video filtergraph for 1 or N camera shots with continuous untouched audio."""
    if not shots:
        shots = _fallback_wide(base_start, total_dur)["shots"]

    tail_ass = f",{ass_filter}" if ass_filter else ""
    if len(shots) == 1:
        s0 = shots[0]
        chain = _single_blur_card_chain(
            v_lbl, "[vpre]", s0.get("layout", "wide_fit"), s0.get("crop", ""),
            crop2_expr=s0.get("crop2", ""), fg_w=fg_w, fg_h=fg_h, y_offset=y_offset, idx=0,
        )
        return f"{chain}[vpre]null{tail_ass},setsar=1,format=yuv420p[v];"

    # Multi-shot camera-cut framing: video-only concat over continuous untouched [a]
    n = len(shots)
    split_outs = "".join(f"[sv{i}]" for i in range(n))
    parts = [f"{v_lbl}split={n}{split_outs};"]
    concat_ins = []
    rel_cursor = 0.0
    for i, s in enumerate(shots):
        d_i = max(0.2, float(s.get("dur") or (s["end"] - s["start"])))
        parts.append(f"[sv{i}]trim=start={rel_cursor:.3f}:duration={d_i:.3f},setpts=PTS-STARTPTS[st{i}];")
        parts.append(
            _single_blur_card_chain(
                f"[st{i}]", f"[so{i}]", s.get("layout", "wide_fit"), s.get("crop", ""),
                crop2_expr=s.get("crop2", ""), fg_w=fg_w, fg_h=fg_h, y_offset=y_offset, idx=i,
            )
        )
        concat_ins.append(f"[so{i}]")
        rel_cursor += d_i
    parts.append(f"{''.join(concat_ins)}concat=n={n}:v=1:a=0{tail_ass},setsar=1,format=yuv420p[v];")
    return "".join(parts)


def _snap_facecam_rect_from_edges(
    grays: list,
    scale: float,
    iw: int,
    ih: int,
    face_box: tuple[float, float, float, float],
    face_center: tuple[float, float],
    face_size: tuple[float, float],
) -> tuple[int, int, int, int] | None:
    """Snap facecam crop to persistent rectangular overlay borders via temporal-median Sobel edges."""
    if len(grays) < 3:
        return None
    try:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]
    except Exception:
        return None

    sh, sw = grays[0].shape[:2]
    med_cx, med_cy = face_center
    med_w, med_h = face_size
    fx0, fy0, fx1, fy1 = face_box

    gx_stack = [cv2.convertScaleAbs(cv2.Sobel(g, cv2.CV_16S, 1, 0, ksize=3)) for g in grays]
    gy_stack = [cv2.convertScaleAbs(cv2.Sobel(g, cv2.CV_16S, 0, 1, ksize=3)) for g in grays]
    med_gx = np.median(np.stack(gx_stack, axis=0), axis=0)
    med_gy = np.median(np.stack(gy_stack, axis=0), axis=0)

    # Spans along which a real webcam rectangle border stays consistently straight across frames
    vy0 = max(0, min(sh - 1, int(fy0 * scale)))
    vy1 = max(vy0 + 8, min(sh, int(fy1 * scale)))
    hx0 = max(0, min(sw - 1, int(fx0 * scale)))
    hx1 = max(hx0 + 8, min(sw, int(fx1 * scale)))

    # Search outward from the face box (allowing tight webcam framing where border sits close to head/chin)
    max_pad_x = med_w * 2.5
    max_pad_y = med_h * 2.0
    in_x = med_w * 0.08
    in_y = med_h * 0.15

    def _pick_outer_border_inner_px(scores, lo: int, prefer: str) -> int | None:
        bg = float(np.median(scores))
        best_v = float(np.max(scores))
        if best_v < max(24.0, bg * 3.0):
            return None
        strong = np.where(scores >= best_v * 0.90)[0]
        if strong.size == 0:
            return None
        # Split into contiguous edge clusters so an inner face/glasses edge cannot mask the outer webcam border
        clusters: list[list[int]] = [[int(strong[0])]]
        for idx in strong[1:]:
            if int(idx) - clusters[-1][-1] <= 3:
                clusters[-1].append(int(idx))
            else:
                clusters.append([int(idx)])
        outer = clusters[0] if prefer in ("left", "top") else clusters[-1]
        best_i = outer[-1] if prefer in ("left", "top") else outer[0]
        return int(round((lo + best_i) / scale))

    def _find_edge_v(lo_px: int, hi_px: int, near_frame_edge: int | None, prefer: str) -> int | None:
        lo = max(0, min(sw - 1, lo_px))
        hi = max(lo + 1, min(sw, hi_px))
        band = med_gx[vy0:vy1, lo:hi]
        if band.size == 0:
            return None
        hit = _pick_outer_border_inner_px(np.percentile(band, 65, axis=0), lo, prefer)
        return hit if hit is not None else near_frame_edge

    def _find_edge_h(lo_px: int, hi_px: int, near_frame_edge: int | None, prefer: str) -> int | None:
        lo = max(0, min(sh - 1, lo_px))
        hi = max(lo + 1, min(sh, hi_px))
        band = med_gy[lo:hi, hx0:hx1]
        if band.size == 0:
            return None
        hit = _pick_outer_border_inner_px(np.percentile(band, 65, axis=1), lo, prefer)
        return hit if hit is not None else near_frame_edge

    near_l = 0 if fx0 <= iw * 0.14 else None
    near_r = iw if (iw - fx1) <= iw * 0.14 else None
    near_t = 0 if fy0 <= ih * 0.12 else None
    near_b = ih if (ih - fy1) <= ih * 0.12 else None

    l_edge = _find_edge_v(int(max(0.0, fx0 - max_pad_x) * scale), int(min(float(iw), fx0 + in_x) * scale), near_l, "left")
    r_edge = _find_edge_v(int(max(0.0, fx1 - in_x) * scale), int(min(float(iw), fx1 + max_pad_x) * scale), near_r, "right")
    t_edge = _find_edge_h(int(max(0.0, fy0 - max_pad_y) * scale), int(min(float(ih), fy0 + in_y) * scale), near_t, "top")
    b_edge = _find_edge_h(int(max(0.0, fy1 - in_y) * scale), int(min(float(ih), fy1 + max_pad_y) * scale), near_b, "bottom")

    if None in (l_edge, r_edge, t_edge, b_edge):
        return None
    x0, x1, y0, y1 = int(l_edge), int(r_edge), int(t_edge), int(b_edge)
    cw, ch = x1 - x0, y1 - y0
    if cw < int(iw * 0.12) or cw > int(iw * 0.44) or ch < int(ih * 0.15) or ch > int(ih * 0.45):
        return None
    aspect = cw / max(1.0, float(ch))
    if aspect < 0.85 or aspect > 2.25:
        return None
    # Verify detected face center sits comfortably inside the snapped rectangle
    if not (x0 + cw * 0.12 <= med_cx <= x1 - cw * 0.12 and y0 + ch * 0.12 <= med_cy <= y1 - ch * 0.12):
        return None
    # Clamp strictly to image bounds & even dims
    x0 = max(0, (x0 // 2) * 2)
    y0 = max(0, (y0 // 2) * 2)
    cw = min(iw - x0, (cw // 2) * 2)
    ch = min(ih - y0, (ch // 2) * 2)
    if cw < 64 or ch < 64:
        return None
    return (x0, y0, cw, ch)


def _compute_gameplay_crop(iw: int, ih: int, cam_rect: tuple[int, int, int, int], top_h: int) -> str:
    """Compute a bottom-panel gameplay crop avoiding duplicate overlap with the facecam overlay."""
    bot_h = max(640, 1920 - int(top_h))
    gp_aspect = 1080.0 / float(bot_h)
    gw = min(iw, int(round(ih * gp_aspect)) // 2 * 2)
    gh = (ih // 2) * 2
    gx0 = ((iw - gw) // 2 // 2) * 2
    cx0, cy0, cw, ch = cam_rect
    cx1 = cx0 + cw
    cam_on_left = (cx0 + cw * 0.5) < (iw * 0.5)
    # Shift gameplay window slightly away from the facecam edge so it isn't duplicated inside gameplay
    if cam_on_left and gx0 < cx1 and (cx1 + gw) <= iw:
        gx0 = min(iw - gw, ((cx1 + 4) // 2) * 2)
    elif (not cam_on_left) and (gx0 + gw) > cx0 and (cx0 - gw) >= 0:
        gx0 = max(0, ((cx0 - gw - 4) // 2) * 2)
    return f"crop={gw}:{gh}:{gx0}:0"


def _recommended_top_height(cw: int, ch: int, default_h: int = 760) -> int:
    """Match top panel height to the facecam aspect ratio so zero pixels are sliced off."""
    if cw <= 0 or ch <= 0:
        return default_h
    aspect = float(cw) / float(ch)
    ideal_h = int(round(1080.0 / max(0.8, aspect)))
    clamped = max(560, min(800, ideal_h))
    return (clamped // 2) * 2


def _find_persistent_facecam(
    boxes_per_frame: list[list[tuple[float, float, float, float]]],
    iw: int,
    ih: int,
    *,
    cam_w_out: int = 1080,
    cam_h_out: int = 760,
    sample_grays: list | None = None,
    sample_scale: float = 1.0,
) -> dict:
    """Locate a stationary streamer facecam overlay by clustering repeated face detections."""
    if not boxes_per_frame or iw <= 0 or ih <= 0:
        return {"found": False, "cam_crop": "", "faces_hits": 0, "reason": "no_samples"}

    # Flatten detections of reasonable webcam-head scale (exclude tiny UI icons & fullscreen portraits)
    pts: list[tuple[int, float, float, float, float, float, float]] = []
    for fi, fboxes in enumerate(boxes_per_frame):
        for x, y, w, h in fboxes:
            if w < iw * 0.028 or w > iw * 0.18 or h < ih * 0.045 or h > ih * 0.28:
                continue
            pts.append((fi, x + w / 2.0, y + h / 2.0, w, h, x, y))

    if not pts:
        return {"found": False, "cam_crop": "", "faces_hits": 0, "reason": "no_facecam_candidates"}

    # Find the densest spatial cluster of face centers across distinct frames
    rad_x = iw * 0.08
    rad_y = ih * 0.10
    best_cluster: list[tuple[int, float, float, float, float, float, float]] = []
    best_frames: set[int] = set()
    for p in pts:
        members = [q for q in pts if abs(q[1] - p[1]) <= rad_x and abs(q[2] - p[2]) <= rad_y]
        fset = {q[0] for q in members}
        if len(fset) > len(best_frames) or (len(fset) == len(best_frames) and len(members) > len(best_cluster)):
            best_cluster = members
            best_frames = fset

    min_hits = max(2, int(len(boxes_per_frame) * 0.35))
    if len(best_frames) < min_hits:
        return {"found": False, "cam_crop": "", "faces_hits": len(best_frames), "reason": "face_not_persistent"}

    cxs = sorted(q[1] for q in best_cluster)
    cys = sorted(q[2] for q in best_cluster)
    ws = sorted(q[3] for q in best_cluster)
    hs = sorted(q[4] for q in best_cluster)
    med_cx = cxs[len(cxs) // 2]
    med_cy = cys[len(cys) // 2]
    med_w = ws[len(ws) // 2]
    med_h = hs[len(hs) // 2]

    # Reject completely frozen static PNG HUD portraits when frame samples are available
    if sample_grays and len(sample_grays) >= 3:
        try:
            import numpy as np  # type: ignore[import-not-found]
            sh, sw = sample_grays[0].shape[:2]
            fx0 = max(0, int((med_cx - med_w * 0.5) * sample_scale))
            fx1 = min(sw, max(fx0 + 4, int((med_cx + med_w * 0.5) * sample_scale)))
            fy0 = max(0, int((med_cy - med_h * 0.5) * sample_scale))
            fy1 = min(sh, max(fy0 + 4, int((med_cy + med_h * 0.5) * sample_scale)))
            patch_stack = np.stack([g[fy0:fy1, fx0:fx1].astype(np.float32) for g in sample_grays], axis=0)
            if float(np.mean(np.std(patch_stack, axis=0))) < 1.2:
                return {"found": False, "cam_crop": "", "faces_hits": len(best_frames), "reason": "static_hud_portrait"}
        except Exception:
            pass

    # Safe full-head + shoulders inner bounding box covering the cluster (never slice head/chin)
    min_fx = min(q[5] for q in best_cluster)
    max_fx = max(q[5] + q[3] for q in best_cluster)
    min_fy = min(q[6] for q in best_cluster)
    max_fy = max(q[6] + q[4] for q in best_cluster)
    safe_x0 = max(0.0, min_fx - med_w * 0.55)
    safe_x1 = min(float(iw), max_fx + med_w * 0.55)
    safe_y0 = max(0.0, min_fy - med_h * 0.65)
    safe_y1 = min(float(ih), max_fy + med_h * 0.90)

    # First try snapping to the real stationary webcam border rectangle (works for any streamer/corner)
    snapped = (
        _snap_facecam_rect_from_edges(
            sample_grays, sample_scale, iw, ih,
            (min_fx, min_fy, max_fx, max_fy),
            (med_cx, med_cy),
            (med_w, med_h),
        )
        if sample_grays
        else None
    )
    if snapped is not None:
        cx0, cy0, cw, ch = snapped
        reason = "opencv_edge_snapped_facecam"
    else:
        # Fallback: generous aspect-matched box guaranteed to contain the entire safe head-to-shoulders box
        cam_aspect = float(cam_w_out) / max(1.0, float(cam_h_out))
        need_w = max(iw * 0.18, safe_x1 - safe_x0, med_w * 3.0)
        need_h = max(ih * 0.22, safe_y1 - safe_y0, med_h * 3.1)
        crop_h = max(need_h, need_w / cam_aspect)
        crop_w = crop_h * cam_aspect
        if crop_w > iw * 0.45:
            crop_w = iw * 0.45
            crop_h = max(need_h, crop_w / cam_aspect)
        if crop_h > ih * 0.45:
            crop_h = ih * 0.45
        ch = max(64, min(ih, (int(round(crop_h)) // 2) * 2))
        cw = max(64, min(iw, (int(round(crop_w)) // 2) * 2))
        # Center on the safe box, clamped so the entire head/chin stays inside the frame
        cx0 = max(0, min(iw - cw, int(round((safe_x0 + safe_x1) / 2.0 - cw / 2.0))))
        cy0 = max(0, min(ih - ch, int(round((safe_y0 + safe_y1) / 2.0 - ch / 2.0))))
        cx0 = (cx0 // 2) * 2
        cy0 = (cy0 // 2) * 2
        reason = "opencv_persistent_facecam"

    rec_top_h = _recommended_top_height(cw, ch, default_h=cam_h_out)
    gp_crop = _compute_gameplay_crop(iw, ih, (cx0, cy0, cw, ch), rec_top_h)
    return {
        "found": True,
        "cam_crop": f"crop={cw}:{ch}:{cx0}:{cy0}",
        "cam_rect": [cx0, cy0, cw, ch],
        "cam_height": rec_top_h,
        "gameplay_crop": gp_crop,
        "faces_hits": len(best_frames),
        "samples": len(boxes_per_frame),
        "center": [round(med_cx / iw, 3), round(med_cy / ih, 3)],
        "reason": reason,
    }


def _detect_facecam_with_cv2(
    src_path: str,
    start: float,
    dur: float,
    *,
    cam_w_out: int = 1080,
    cam_h_out: int = 760,
) -> dict:
    import cv2  # type: ignore[import-not-found]

    cap = cv2.VideoCapture(src_path)
    if not cap.isOpened():
        return {"found": False, "cam_crop": "", "faces_hits": 0, "reason": "cv2_open_failed"}
    try:
        iw = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        ih = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if iw <= 0 or ih <= 0:
            return {"found": False, "cam_crop": "", "faces_hits": 0, "reason": "cv2_bad_dims"}
        casc_dir = Path(cv2.data.haarcascades)
        front_casc = cv2.CascadeClassifier(str(casc_dir / "haarcascade_frontalface_default.xml"))
        prof_casc = cv2.CascadeClassifier(str(casc_dir / "haarcascade_profileface.xml"))
        yunet = None
        yunet_path = _find_yunet_model_path()
        if yunet_path and hasattr(cv2, "FaceDetectorYN"):
            try:
                yunet = cv2.FaceDetectorYN.create(yunet_path, "", (320, 320), 0.55, 0.3, 5000)
            except Exception:
                yunet = None
        if yunet is None and front_casc.empty():
            return {"found": False, "cam_crop": "", "faces_hits": 0, "reason": "cv2_missing_cascade"}

        n_samples = 12
        scale = min(1.0, 960.0 / float(iw))
        boxes_per_frame: list[list[tuple[float, float, float, float]]] = []
        sample_grays: list = []
        for i in range(n_samples):
            t = float(start) + max(0.05, float(dur) * (0.05 + 0.90 * i / max(1, n_samples - 1)))
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, t * 1000.0))
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            small = cv2.resize(frame, (max(1, int(iw * scale)), max(1, int(ih * scale)))) if scale < 1.0 else frame
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            sample_grays.append(gray)
            raw_boxes = _detect_faces_frame(small, cv2, front_casc, prof_casc, yunet=yunet)
            boxes = _dedup_boxes(raw_boxes)
            boxes_per_frame.append([(x / scale, y / scale, w / scale, h / scale) for x, y, w, h in boxes])
        return _find_persistent_facecam(
            boxes_per_frame, iw, ih,
            cam_w_out=cam_w_out, cam_h_out=cam_h_out,
            sample_grays=sample_grays, sample_scale=scale,
        )
    except Exception as exc:
        return {"found": False, "cam_crop": "", "faces_hits": 0, "reason": f"cv2_error:{type(exc).__name__}"}
    finally:
        cap.release()


def build_top_cam_chain(
    cam_crop: str,
    top_h: int,
    *,
    in_lbl: str = "[cam]",
    out_lbl: str = "[topcam]",
) -> str:
    """Fit the entire detected facecam into 1080xtop_h with zero head/edge slicing."""
    m = re.fullmatch(r"crop=(\d+):(\d+):(\d+):(\d+)", str(cam_crop or "").strip())
    if m:
        cw, ch = int(m.group(1)), int(m.group(2))
        if cw > 0 and ch > 0:
            cam_aspect = cw / float(ch)
            panel_aspect = 1080.0 / max(1.0, float(top_h))
            # Use full-frame decrease over blurred cam fill whenever aspect differs by >8%
            if abs(cam_aspect - panel_aspect) / panel_aspect > 0.08:
                bg_w = 270
                bg_h = max(64, (int(round(top_h / 4.0)) // 2) * 2)
                return (
                    f"{in_lbl}{cam_crop},split=2[cbg][cfg];"
                    f"[cbg]scale={bg_w}:{bg_h}:force_original_aspect_ratio=increase,crop={bg_w}:{bg_h},"
                    f"gblur=sigma=18,eq=brightness=-0.10:saturation=1.15,scale=1080:{top_h},setsar=1[cbg2];"
                    f"[cfg]scale=1080:{top_h}:force_original_aspect_ratio=decrease:flags=lanczos,setsar=1[cfg2];"
                    f"[cbg2][cfg2]overlay=(W-w)/2:(H-h)/2,setsar=1{out_lbl};"
                )
    return (
        f"{in_lbl}{cam_crop},"
        f"scale=1080:{top_h}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop=1080:{top_h},setsar=1{out_lbl};"
    )


def detect_facecam_box(
    src_path: str | Path,
    start: float,
    dur: float,
    *,
    cam_w_out: int = 1080,
    cam_h_out: int = 760,
) -> dict:
    """Detect persistent corner facecam coordinates via OpenCV (auto-delegating to .venv/bin/python)."""
    if os.getenv("CLIPFORGE_SMART_REFRAME", "auto").strip().lower() in ("0", "false", "no", "off"):
        return {"found": False, "cam_crop": "", "faces_hits": 0, "reason": "disabled"}
    try:
        import cv2  # noqa: F401
        return _detect_facecam_with_cv2(str(src_path), float(start), float(dur), cam_w_out=cam_w_out, cam_h_out=cam_h_out)
    except Exception:
        pass

    cands = _delegate_python_candidates()
    cur_exe = os.path.abspath(sys.executable)
    for py in cands:
        pp = Path(py)
        # Compare abspath (NOT resolve()): venv pythons are symlinks to the same base binary
        if not pp.is_file() or os.path.abspath(str(pp)) == cur_exe:
            continue
        try:
            proc = subprocess.run(
                [
                    str(pp), str(Path(__file__).resolve()),
                    "--task", "facecam",
                    "--src", str(src_path),
                    "--start", str(start),
                    "--dur", str(dur),
                    "--fg-w", str(cam_w_out),
                    "--fg-h", str(cam_h_out),
                ],
                capture_output=True, text=True, timeout=_reframe_timeout_sec(),
            )
            if proc.returncode == 0 and (proc.stdout or "").strip():
                data = json.loads(proc.stdout.strip().splitlines()[-1])
                if isinstance(data, dict) and "found" in data:
                    crop_val = str(data.get("cam_crop") or "").strip()
                    if crop_val and not _is_safe_crop_expr(crop_val):
                        return {"found": False, "cam_crop": "", "faces_hits": 0, "reason": "invalid_delegated_crop"}
                    gp_crop = str(data.get("gameplay_crop") or "").strip()
                    if gp_crop and not _is_safe_crop_expr(gp_crop):
                        gp_crop = ""
                    out = {
                        "found": bool(data.get("found")),
                        "cam_crop": crop_val,
                        "faces_hits": int(data.get("faces_hits") or 0),
                        "reason": str(data.get("reason") or ""),
                    }
                    if gp_crop:
                        out["gameplay_crop"] = gp_crop
                    if data.get("cam_height"):
                        try:
                            out["cam_height"] = max(560, min(800, int(data["cam_height"])))
                        except (TypeError, ValueError):
                            pass
                    if isinstance(data.get("cam_rect"), list) and len(data["cam_rect"]) == 4:
                        try:
                            out["cam_rect"] = [int(v) for v in data["cam_rect"]]
                        except (TypeError, ValueError):
                            pass
                    return out
        except Exception:
            continue
    return {"found": False, "cam_crop": "", "faces_hits": 0, "reason": "no_cv2"}


def main() -> int:
    ap = argparse.ArgumentParser(description="Analyze camera cuts & face-aware framing.")
    ap.add_argument("--task", choices=["blur_card", "facecam"], default="blur_card")
    ap.add_argument("--src", required=True)
    ap.add_argument("--start", type=float, required=True)
    ap.add_argument("--dur", type=float, required=True)
    ap.add_argument("--fg-w", type=int, default=1080)
    ap.add_argument("--fg-h", type=int, default=1140)
    args = ap.parse_args()
    if args.task == "facecam":
        res = _detect_facecam_with_cv2(args.src, args.start, args.dur, cam_w_out=args.fg_w, cam_h_out=args.fg_h)
    else:
        res = _analyze_with_cv2(args.src, args.start, args.dur, fg_w=args.fg_w, fg_h=args.fg_h)
    print(json.dumps(res, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
