#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fast, robust video editing engine for Sadeem Video Editor using FFmpeg subprocess pipelines.
Features:
- Stream-copy fast path for single kept segment trimming without re-encoding (instant, lossless).
- Multi-segment cutting, concatenation, and per-segment speed alterations (0.5x .. 4.0x) via filter_complex.
- Independent temporal vector markup overlays and native temporal boxblur regions.
- Audio volume adjustment, partial mute ranges, smooth audio fade in/out.
- External audio track insertion with timeline offset, duration trimming, mixing or replacing original audio.
- Export resolution scaling (native, 1080p, 720p) and GIF export with high-quality palette generation.
- Real-time progress monitoring via `-progress pipe:1`, clean cancellation, and atomic file replacement.
"""

import collections
import glob
import os
import re
import shutil
import subprocess
import tempfile
import threading

_FFMPEG_BIN = shutil.which("ffmpeg")
_FFPROBE_BIN = shutil.which("ffprobe")
_DETECTED_ENCODER = None
_DETECTED_VAAPI_DEVICE = None


def _find_vaapi_device():
    """Return an existing DRM render node path if available, else None."""
    if os.path.exists("/dev/dri/renderD128"):
        return "/dev/dri/renderD128"
    nodes = sorted(glob.glob("/dev/dri/renderD*"))
    return nodes[0] if nodes else None


def _vaapi_pipeline_supported(vaapi_dev):
    """Verify full `-vaapi_device` + `format=nv12,hwupload` + `h264_vaapi` encode works."""
    if not _FFMPEG_BIN or not vaapi_dev or not os.path.exists(vaapi_dev):
        return False
    cmd = [
        _FFMPEG_BIN, "-y", "-hide_banner", "-v", "error",
        "-vaapi_device", vaapi_dev,
        "-f", "lavfi", "-i", "color=black:s=64x64:d=0.04",
        "-vf", "format=nv12,hwupload",
        "-c:v", "h264_vaapi",
        "-frames:v", "1",
        "-f", "null", "-",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0, check=False)
        return res.returncode == 0
    except Exception:
        return False


def _detect_h264_encoder():
    """Detect the best available H.264 video encoder on the host."""
    global _DETECTED_ENCODER, _DETECTED_VAAPI_DEVICE
    if _DETECTED_ENCODER is not None:
        return _DETECTED_ENCODER

    if not _FFMPEG_BIN:
        _DETECTED_ENCODER = "libx264"
        return _DETECTED_ENCODER

    try:
        res = subprocess.run(
            [_FFMPEG_BIN, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        encoders = res.stdout
    except Exception:
        encoders = ""

    # Prefer verified hardware VA-API before software H.264 encoders
    for enc in ["h264_vaapi", "libx264", "libopenh264", "mpeg4"]:
        if enc in encoders:
            if enc == "h264_vaapi":
                vaapi_dev = _find_vaapi_device()
                if vaapi_dev and _vaapi_pipeline_supported(vaapi_dev):
                    _DETECTED_VAAPI_DEVICE = vaapi_dev
                    _DETECTED_ENCODER = enc
                    return enc
                continue
            _DETECTED_ENCODER = enc
            return enc

    _DETECTED_ENCODER = "libx264"
    return _DETECTED_ENCODER


def _has_audio_stream(path):
    """Accurately check whether the input video file contains an audio stream."""
    if not _FFPROBE_BIN or not os.path.isfile(path):
        return False
    cmd = [
        _FFPROBE_BIN,
        "-v", "error",
        "-select_streams", "a",
        "-show_entries", "stream=index",
        "-of", "csv=p=0",
        path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0, check=False)
        return bool(res.stdout.strip())
    except Exception:
        return False


_MP4_COMPAT_VIDEO_CODECS = frozenset({"h264", "hevc", "h265", "mpeg4", "av1"})
_MP4_COMPAT_AUDIO_CODECS = frozenset({"aac", "mp3", "alac", "ac3", "eac3"})

_CONTAINER_STREAM_COPY_CODECS = {
    ".mp4": (_MP4_COMPAT_VIDEO_CODECS, _MP4_COMPAT_AUDIO_CODECS),
    ".m4v": (_MP4_COMPAT_VIDEO_CODECS, _MP4_COMPAT_AUDIO_CODECS),
    ".mov": (_MP4_COMPAT_VIDEO_CODECS, _MP4_COMPAT_AUDIO_CODECS),
    ".mkv": (
        frozenset({"h264", "hevc", "h265", "vp8", "vp9", "av1", "mpeg4", "theora"}),
        frozenset({"aac", "mp3", "opus", "vorbis", "flac", "ac3", "eac3", "pcm_s16le"}),
    ),
    ".webm": (
        frozenset({"vp8", "vp9", "av1"}),
        frozenset({"opus", "vorbis"}),
    ),
    ".ogv": (
        frozenset({"theora"}),
        frozenset({"vorbis", "opus"}),
    ),
    ".ogg": (
        frozenset({"theora"}),
        frozenset({"vorbis", "opus"}),
    ),
    ".wmv": (
        frozenset({"wmv1", "wmv2", "wmv3", "vc1"}),
        frozenset({"wmav1", "wmav2", "mp3"}),
    ),
    ".asf": (
        frozenset({"wmv1", "wmv2", "wmv3", "vc1"}),
        frozenset({"wmav1", "wmav2", "mp3"}),
    ),
    ".avi": (
        frozenset({"mpeg4", "h264", "msmpeg4v3", "msmpeg4v2"}),
        frozenset({"mp3", "aac", "ac3", "pcm_s16le"}),
    ),
}

_AVAILABLE_ENCODERS = None


def _get_available_encoders():
    """Return a cached set of available ffmpeg encoder names."""
    global _AVAILABLE_ENCODERS
    if _AVAILABLE_ENCODERS is not None:
        return _AVAILABLE_ENCODERS
    found = set()
    if _FFMPEG_BIN:
        try:
            res = subprocess.run(
                [_FFMPEG_BIN, "-hide_banner", "-encoders"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            for line in (res.stdout or "").splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and len(parts[0]) == 6 and parts[0][0] in ("V", "A", "S"):
                    found.add(parts[1])
        except Exception:
            pass
    _AVAILABLE_ENCODERS = found
    return found


def _select_container_encoding(ext, target_br):
    """Return (video_args, audio_args, use_vaapi) matching the target container extension, or None."""
    ext = (ext or ".mp4").lower()
    encoders = _get_available_encoders()

    if ext in (".mp4", ".m4v", ".mov", ".mkv"):
        enc = _detect_h264_encoder()
        if enc == "libopenh264":
            v_args = ["-c:v", "libopenh264", "-b:v", target_br, "-pix_fmt", "yuv420p"]
            use_vaapi = False
        elif enc == "h264_vaapi":
            v_args = ["-c:v", "h264_vaapi", "-qp", "22"]
            use_vaapi = True
        elif enc == "mpeg4":
            v_args = ["-c:v", "mpeg4", "-q:v", "4", "-pix_fmt", "yuv420p"]
            use_vaapi = False
        else:
            v_args = ["-c:v", "libx264", "-preset", "fast", "-crf", "21", "-pix_fmt", "yuv420p"]
            use_vaapi = False
        a_args = ["-c:a", "aac", "-b:a", "192k"]
        return v_args, a_args, use_vaapi

    if ext == ".webm":
        if "libvpx-vp9" in encoders:
            v_args = [
                "-c:v", "libvpx-vp9",
                "-crf", "32", "-b:v", "0",
                "-deadline", "realtime", "-cpu-used", "5",
                "-pix_fmt", "yuv420p",
            ]
        elif "libvpx" in encoders:
            v_args = ["-c:v", "libvpx", "-b:v", target_br, "-pix_fmt", "yuv420p"]
        else:
            return None
        if "libopus" in encoders:
            a_args = ["-c:a", "libopus", "-b:a", "128k"]
        elif "libvorbis" in encoders:
            a_args = ["-c:a", "libvorbis", "-q:a", "5"]
        else:
            return None
        return v_args, a_args, False

    if ext in (".ogv", ".ogg"):
        if "libtheora" not in encoders:
            return None
        v_args = ["-c:v", "libtheora", "-q:v", "7", "-pix_fmt", "yuv420p"]
        if "libvorbis" in encoders:
            a_args = ["-c:a", "libvorbis", "-q:a", "5"]
        elif "libopus" in encoders:
            a_args = ["-c:a", "libopus", "-b:a", "128k"]
        else:
            return None
        return v_args, a_args, False

    if ext in (".wmv", ".asf"):
        if "wmv2" in encoders:
            v_args = ["-c:v", "wmv2", "-b:v", target_br, "-pix_fmt", "yuv420p"]
        elif "wmv1" in encoders:
            v_args = ["-c:v", "wmv1", "-b:v", target_br, "-pix_fmt", "yuv420p"]
        else:
            return None
        if "wmav2" in encoders:
            a_args = ["-c:a", "wmav2", "-b:a", "192k"]
        elif "wmav1" in encoders:
            a_args = ["-c:a", "wmav1", "-b:a", "192k"]
        else:
            return None
        return v_args, a_args, False

    if ext == ".avi":
        if "mpeg4" in encoders:
            v_args = ["-c:v", "mpeg4", "-q:v", "4", "-pix_fmt", "yuv420p"]
        else:
            return None
        if "libmp3lame" in encoders:
            a_args = ["-c:a", "libmp3lame", "-b:a", "192k"]
        else:
            a_args = ["-c:a", "aac", "-b:a", "192k"]
        return v_args, a_args, False

    return None


def can_encode_extension(ext):
    """Return True iff Sadeem can faithfully encode into the container matching `ext`."""
    ext = (ext or "").lower()
    if not ext:
        return False
    return _select_container_encoding(ext, "4M") is not None


def _get_stream_codecs(path):
    """Return (video_codec, audio_codec) lowercase names via ffprobe, or ('', '') on failure."""
    if not _FFPROBE_BIN or not os.path.isfile(path):
        return "", ""
    v_codec = ""
    a_codec = ""
    for sel, target in (("v:0", "v"), ("a:0", "a")):
        try:
            res = subprocess.run(
                [
                    _FFPROBE_BIN, "-v", "error",
                    "-select_streams", sel,
                    "-show_entries", "stream=codec_name",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    path,
                ],
                capture_output=True, text=True, timeout=3.0, check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                val = res.stdout.strip().splitlines()[0].strip().lower()
                if target == "v":
                    v_codec = val
                else:
                    a_codec = val
        except Exception:
            pass
    return v_codec, a_codec


def _is_stream_copy_compatible(input_path, out_ext, has_audio, include_audio, vid_w, vid_h):
    """Return True iff input codecs & dimensions can safely be stream-copied into out_ext."""
    if vid_w > 0 and vid_h > 0 and (vid_w % 2 != 0 or vid_h % 2 != 0):
        return False
    ext = (out_ext or ".mp4").lower()
    compat = _CONTAINER_STREAM_COPY_CODECS.get(ext)
    if compat is None:
        return False
    allowed_v, allowed_a = compat
    v_codec, a_codec = _get_stream_codecs(input_path)
    if not v_codec or v_codec not in allowed_v:
        return False
    if has_audio and include_audio and a_codec and a_codec not in allowed_a:
        return False
    return True


def _get_video_dimensions(path):
    """Retrieve (width, height) in pixels of the primary video stream via ffprobe."""
    if not _FFPROBE_BIN or not os.path.isfile(path):
        return 0, 0
    cmd = [
        _FFPROBE_BIN,
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-of", "csv=p=0:s=x",
        path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0, check=False)
        if res.returncode == 0 and res.stdout.strip():
            parts = res.stdout.strip().splitlines()[0].split("x")
            if len(parts) == 2:
                return int(parts[0]), int(parts[1])
    except Exception:
        pass
    return 0, 0


def clamp_box_to_video(x, y, w, h, vid_w, vid_h, even=True):
    """Clamp (x, y, w, h) within [0..vid_w, 0..vid_h] with >=2px size and optional even alignment."""
    fx = max(0.0, float(x))
    fy = max(0.0, float(y))
    fw = max(2.0, float(w))
    fh = max(2.0, float(h))

    if even:
        ix = int(fx // 2 * 2)
        iy = int(fy // 2 * 2)
        iw = max(2, int(fw // 2 * 2))
        ih = max(2, int(fh // 2 * 2))
    else:
        ix = int(round(fx))
        iy = int(round(fy))
        iw = max(2, int(round(fw)))
        ih = max(2, int(round(fh)))

    if vid_w and vid_w >= 2:
        max_w = max(2, (int(vid_w) // 2) * 2 if even else int(vid_w))
        ix = max(0, min(ix, max_w - 2))
        iw = max(2, min(iw, max_w - ix))
        if even:
            iw = max(2, (iw // 2) * 2)
    if vid_h and vid_h >= 2:
        max_h = max(2, (int(vid_h) // 2) * 2 if even else int(vid_h))
        iy = max(0, min(iy, max_h - 2))
        ih = max(2, min(ih, max_h - iy))
        if even:
            ih = max(2, (ih // 2) * 2)

    return ix, iy, iw, ih


def _get_duration(path):
    """Retrieve video duration in seconds via ffprobe."""
    if not _FFPROBE_BIN or not os.path.isfile(path):
        return 0.0
    cmd = [
        _FFPROBE_BIN,
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0, check=False)
        if res.returncode == 0 and res.stdout.strip():
            return float(res.stdout.strip())
    except Exception:
        pass
    return 0.0


def map_source_time_to_output(src_t, effective_segments):
    """Map a source-timeline timestamp to output video time across kept segments and speeds."""
    t = float(src_t)
    out_t = 0.0
    for seg_s, seg_e, seg_sp in effective_segments:
        sp = max(0.05, float(seg_sp))
        if t <= seg_s:
            return out_t
        if t <= seg_e:
            return out_t + (t - seg_s) / sp
        out_t += (seg_e - seg_s) / sp
    return out_t


def _build_atempo_filter(speed):
    """Construct chained atempo filters for audio speed adjustment outside [0.5, 2.0]."""
    sp = float(speed)
    filters = []
    while sp > 2.0:
        filters.append("atempo=2.0")
        sp /= 2.0
    while sp < 0.5:
        filters.append("atempo=0.5")
        sp /= 0.5
    if abs(sp - 1.0) > 0.01:
        filters.append(f"atempo={sp:.4f}")
    return ",".join(filters) if filters else None


def export_video(
    input_path,
    output_path,
    trim_start=None,
    trim_end=None,
    kept_segments=None,
    mute_all=False,
    mute_original=False,
    mute_ranges=None,
    original_volume=1.0,
    audio_fade=False,
    external_audio=None,
    external_audio_clips=None,
    crop_box=None,
    overlay_png_path=None,
    overlay_start=None,
    overlay_end=None,
    overlay_items=None,
    blur_items=None,
    export_resolution="native",
    export_format="mp4",
    progress_callback=None,
    cancel_event=None,
):
    """
    Export edited video with optimal speed and quality.

    Arguments:
    - input_path: path to source video file
    - output_path: destination file path
    - trim_start, trim_end: start/end times in seconds (single-segment fallback)
    - kept_segments: list of (start_sec, end_sec) or (start_sec, end_sec, speed)
    - mute_all: bool, drop audio entirely
    - mute_ranges: list of (start_sec, end_sec) for partial audio silencing
    - original_volume: float multiplier (0.0 .. 2.0)
    - audio_fade: bool, apply 0.5s fade in and fade out
    - external_audio: dict {"path", "timeline_start", "duration", "volume", "replace_original"}
    - crop_box: tuple of (x, y, w, h) in pixels
    - overlay_png_path: path to single RGBA PNG image
    - overlay_start, overlay_end: time range in seconds for single overlay
    - overlay_items: list of dicts with {"png_path", "out_ranges": [(s, e), ...]}
    - blur_items: list of dicts with {"out_s", "out_e", "x", "y", "w", "h"}
    - export_resolution: "native", "1080p", or "720p"
    - export_format: "mp4" or "gif"
    - progress_callback: func(fraction: float, time_sec: float)
    - cancel_event: threading.Event to abort processing

    Returns:
    (success: bool, error_msg: str or None)
    """
    if not _FFMPEG_BIN:
        return False, "FFmpeg binary not found in PATH"
    if not os.path.isfile(input_path):
        return False, f"Input video file not found: {input_path}"

    total_in_dur = _get_duration(input_path)
    vid_w, vid_h = _get_video_dimensions(input_path)

    # 1. Resolve kept segments: (start, end, speed)
    effective_segments = []
    if kept_segments and len(kept_segments) > 0:
        for item in kept_segments:
            if isinstance(item, (list, tuple)):
                s = float(item[0])
                e = float(item[1])
                sp = float(item[2]) if len(item) > 2 else 1.0
            elif isinstance(item, dict):
                s = float(item.get("start", 0.0))
                e = float(item.get("end", 0.0))
                sp = float(item.get("speed", 1.0))
            else:
                continue

            s_f = max(0.0, s)
            e_f = min(total_in_dur, e) if total_in_dur > 0 else e
            if e_f > s_f + 0.01:
                effective_segments.append((s_f, e_f, max(0.05, sp)))

    if not effective_segments:
        eff_start = max(0.0, float(trim_start)) if trim_start is not None else 0.0
        eff_end = float(trim_end) if (trim_end is not None and trim_end > 0) else total_in_dur
        if eff_end <= eff_start:
            eff_end = total_in_dur if total_in_dur > eff_start else eff_start + 1.0
        effective_segments.append((eff_start, eff_end, 1.0))

    target_duration = max(0.1, sum((e - s) / sp for s, e, sp in effective_segments))
    has_audio = _has_audio_stream(input_path)

    # 2. Check conditions (ignore no-op full-frame crop_box so stream copy remains eligible)
    src_w, src_h = _get_video_dimensions(input_path)
    has_crop = bool(crop_box and len(crop_box) == 4 and crop_box[2] > 0 and crop_box[3] > 0)
    if has_crop and src_w > 0 and src_h > 0:
        cx_c, cy_c, cw_c, ch_c = crop_box
        if cx_c <= 1 and cy_c <= 1 and cw_c >= src_w - 1 and ch_c >= src_h - 1:
            has_crop = False
    has_blur = bool(blur_items and len(blur_items) > 0)
    has_multi_overlays = bool(overlay_items and len(overlay_items) > 0)
    has_single_overlay = bool(overlay_png_path and os.path.isfile(overlay_png_path))
    has_overlay = has_multi_overlays or has_single_overlay
    has_partial_mute = bool(mute_ranges and len(mute_ranges) > 0 and not mute_all and not mute_original and has_audio)
    
    # Check external audio (either list of clips or single dict)
    active_ext_clips = []
    if external_audio_clips and not mute_all:
        for c in external_audio_clips:
            if c and c.get("path") and os.path.isfile(c.get("path")):
                active_ext_clips.append(c)
    elif external_audio and external_audio.get("path") and os.path.isfile(external_audio.get("path")) and not mute_all:
        active_ext_clips.append(external_audio)

    has_ext_audio = bool(active_ext_clips)
    has_speed_change = any(abs(sp - 1.0) > 0.01 for _s, _e, sp in effective_segments)
    has_volume_change = has_audio and not mute_original and not mute_all and abs(float(original_volume) - 1.0) > 0.01
    is_multi_segment = len(effective_segments) > 1
    is_gif = (export_format or "").lower() == "gif"
    needs_scale = export_resolution in ("1080p", "720p")
    orig_ext = os.path.splitext(output_path)[1].lower()
    if is_gif:
        ext = ".gif"
    elif not orig_ext:
        ext = ".mp4"
    elif can_encode_extension(orig_ext):
        ext = orig_ext
    else:
        return False, f"Unsupported output container extension '{orig_ext}' (save as .mp4 copy instead)"
    stream_copy_compat = _is_stream_copy_compatible(
        input_path,
        ext,
        has_audio,
        not (mute_all or mute_original),
        vid_w,
        vid_h,
    )
    can_stream_copy = (
        stream_copy_compat
        and not is_multi_segment
        and effective_segments[0][0] <= 0.05
        and not has_speed_change
        and not has_crop
        and not has_blur
        and not has_overlay
        and not has_partial_mute
        and not has_ext_audio
        and not audio_fade
        and not has_volume_change
        and not is_gif
        and not needs_scale
    )

    # Temporary output for atomic write (unique per export & matching container extension)
    out_dir = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(out_dir, exist_ok=True)
    fd_tmp, tmp_out = tempfile.mkstemp(prefix=".sadeem_export_", suffix=ext, dir=out_dir)
    os.close(fd_tmp)
    use_faststart = ext in (".mp4", ".m4v", ".mov")

    cmd = [_FFMPEG_BIN, "-y", "-hide_banner"]

    # -------------------------------------------------------------------------
    # CASE 1: STREAM COPY FAST PATH
    # Single segment, 1.0x speed, no crop/blur/overlays/audio edits
    # -------------------------------------------------------------------------
    if can_stream_copy:
        s0, e0, _sp = effective_segments[0]
        seg_dur = max(0.1, e0 - s0)
        if s0 > 0.05:
            cmd.extend(["-ss", f"{s0:.3f}"])
        cmd.extend(["-i", input_path])
        cmd.extend(["-t", f"{seg_dur:.3f}"])
        cmd.extend(["-c:v", "copy"])
        if mute_all or mute_original or not has_audio:
            cmd.append("-an")
        else:
            cmd.extend(["-c:a", "copy"])
        if use_faststart:
            cmd.extend(["-movflags", "+faststart"])

    # -------------------------------------------------------------------------
    # CASE 2: FULL RE-ENCODE PIPELINE
    # -------------------------------------------------------------------------
    else:
        # Resolution-aware bitrate for fixed-bitrate/container encoders
        eff_h = 720 if export_resolution == "720p" else (1080 if export_resolution == "1080p" else (src_h or 1080))
        if eff_h >= 2160:
            target_br = "18M"
        elif eff_h >= 1440:
            target_br = "12M"
        elif eff_h >= 1080:
            target_br = "8M"
        else:
            target_br = "4M"

        enc_profile = None if is_gif else _select_container_encoding(ext, target_br)
        if not is_gif and enc_profile is None:
            if os.path.isfile(tmp_out):
                try:
                    os.remove(tmp_out)
                except OSError:
                    pass
            return False, f"No ffmpeg encoder available for container '{ext}'"

        use_vaapi = bool(enc_profile and enc_profile[2])
        if use_vaapi and _DETECTED_VAAPI_DEVICE:
            cmd.extend(["-vaapi_device", _DETECTED_VAAPI_DEVICE])

        # Input 0: Main Video
        cmd.extend(["-i", input_path])
        input_count = 1

        # Additional Inputs: Single overlay PNG
        single_ov_input_idx = None
        if has_single_overlay and not has_multi_overlays:
            cmd.extend(["-i", overlay_png_path])
            single_ov_input_idx = input_count
            input_count += 1

        # Additional Inputs: Multi overlay PNGs
        multi_ov_indices = []
        if has_multi_overlays:
            for item in overlay_items:
                p = item.get("png_path")
                if p and os.path.isfile(p):
                    cmd.extend(["-i", p])
                    multi_ov_indices.append((input_count, item.get("out_ranges", [])))
                    input_count += 1

        # Additional Input(s): External audio file(s)
        ext_audio_inputs = []
        if has_ext_audio:
            for clip in active_ext_clips:
                cmd.extend(["-i", clip["path"]])
                ext_audio_inputs.append((input_count, clip))
                input_count += 1

        filter_parts = []
        n_segs = len(effective_segments)

        # 1. Video Trimming and Speed Adjustment
        for i, (s, e, sp) in enumerate(effective_segments):
            pts_factor = 1.0 / sp
            filter_parts.append(
                f"[0:v]trim=start={s:.3f}:end={e:.3f},setpts=(PTS-STARTPTS)*{pts_factor:.6f}[v{i}]"
            )

        # 2. Audio Processing (Original track)
        replace_orig_audio = any(c.get("replace_original", False) for c in active_ext_clips)
        include_orig_audio = has_audio and not mute_all and not mute_original and not replace_orig_audio and not is_gif

        if include_orig_audio:
            af_filters = []
            if has_partial_mute:
                for ms, me in mute_ranges:
                    af_filters.append(f"volume=enable='between(t,{ms:.3f},{me:.3f})':volume=0")
            if has_volume_change:
                af_filters.append(f"volume={float(original_volume):.3f}")

            if af_filters:
                af_str = ",".join(af_filters)
                filter_parts.append(f"[0:a]{af_str}[a_src]")
                a_in_label = "a_src"
            else:
                a_in_label = "0:a"

            if n_segs > 1:
                splits = "".join(f"[a_in_{i}]" for i in range(n_segs))
                filter_parts.append(f"[{a_in_label}]asplit={n_segs}{splits}")
                for i, (s, e, sp) in enumerate(effective_segments):
                    af_sp = _build_atempo_filter(sp)
                    tempo_str = f",{af_sp}" if af_sp else ""
                    filter_parts.append(
                        f"[a_in_{i}]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS{tempo_str}[a{i}]"
                    )
            else:
                s0, e0, sp0 = effective_segments[0]
                af_sp = _build_atempo_filter(sp0)
                tempo_str = f",{af_sp}" if af_sp else ""
                filter_parts.append(
                    f"[{a_in_label}]atrim=start={s0:.3f}:end={e0:.3f},asetpts=PTS-STARTPTS{tempo_str}[a0]"
                )

        # 3. Concatenate Segments
        if n_segs > 1:
            if include_orig_audio:
                cat_inputs = "".join(f"[v{i}][a{i}]" for i in range(n_segs))
                filter_parts.append(f"{cat_inputs}concat=n={n_segs}:v=1:a=1[vcat][acat_raw]")
            else:
                cat_inputs = "".join(f"[v{i}]" for i in range(n_segs))
                filter_parts.append(f"{cat_inputs}concat=n={n_segs}:v=1:a=0[vcat]")
            cur_v_label = "vcat"
        else:
            cur_v_label = "v0"
            if include_orig_audio:
                filter_parts.append("[a0]anull[acat_raw]")

        # 4. Temporal Blur Regions
        if has_blur:
            for b_idx, b_item in enumerate(blur_items):
                out_s = max(0.0, float(b_item.get("out_s", 0.0)))
                out_e = min(target_duration, float(b_item.get("out_e", target_duration)))
                bx, by, bw, bh = clamp_box_to_video(
                    b_item.get("x", 0), b_item.get("y", 0),
                    b_item.get("w", 2), b_item.get("h", 2),
                    vid_w, vid_h, even=True,
                )
                b_style = str(b_item.get("blur_style") or b_item.get("style", "pixelate")).lower()
                strength = max(1, min(100, int(b_item.get("blur_strength") or b_item.get("strength", 50))))
                nxt_v = f"vb_{b_idx}"

                if b_style == "solid":
                    filter_parts.append(
                        f"[{cur_v_label}]drawbox=x={bx}:y={by}:w={bw}:h={bh}:color=black@1.0:t=fill:enable='between(t,{out_s:.3f},{out_e:.3f})'[{nxt_v}]"
                    )
                elif b_style == "frosted":
                    sigma = max(4.0, round(4.0 + (strength / 100.0) * 28.0, 1))
                    filter_parts.append(
                        f"[{cur_v_label}]split[bbase_{b_idx}][bsrc_{b_idx}];"
                        f"[bsrc_{b_idx}]crop={bw}:{bh}:{bx}:{by},gblur=sigma={sigma:.1f}:steps=2,eq=brightness=0.14:saturation=0.75[bblur_{b_idx}];"
                        f"[bbase_{b_idx}][bblur_{b_idx}]overlay={bx}:{by}:enable='between(t,{out_s:.3f},{out_e:.3f})'[{nxt_v}]"
                    )
                else:  # pixelate (default)
                    blk = max(6, int(round(6 + (strength / 100.0) * 38)))
                    filter_parts.append(
                        f"[{cur_v_label}]split[bbase_{b_idx}][bsrc_{b_idx}];"
                        f"[bsrc_{b_idx}]crop={bw}:{bh}:{bx}:{by},scale=max(2\\,iw/{blk}):max(2\\,ih/{blk}):flags=neighbor,scale={bw}:{bh}:flags=neighbor[bblur_{b_idx}];"
                        f"[bbase_{b_idx}][bblur_{b_idx}]overlay={bx}:{by}:enable='between(t,{out_s:.3f},{out_e:.3f})'[{nxt_v}]"
                    )
                cur_v_label = nxt_v

        # 5. Vector Markup Overlays
        if single_ov_input_idx is not None:
            ov_s = max(0.0, float(overlay_start) if overlay_start is not None else 0.0)
            ov_e = max(0.0, float(overlay_end) if overlay_end is not None else target_duration)
            nxt_v = "v_single_ov"
            filter_parts.append(
                f"[{cur_v_label}][{single_ov_input_idx}:v]overlay=0:0:enable='between(t,{ov_s:.3f},{ov_e:.3f})'[{nxt_v}]"
            )
            cur_v_label = nxt_v

        if has_multi_overlays:
            for m_idx, (in_idx, ranges) in enumerate(multi_ov_indices):
                nxt_v = f"v_multi_ov_{m_idx}"
                if ranges:
                    enables = "+".join(f"between(t,{rs:.3f},{re:.3f})" for rs, re in ranges)
                else:
                    enables = f"between(t,0,{target_duration:.3f})"
                filter_parts.append(
                    f"[{cur_v_label}][{in_idx}:v]overlay=0:0:enable='{enables}'[{nxt_v}]"
                )
                cur_v_label = nxt_v

        # 6. Spatial Crop
        if has_crop:
            cx, cy, cw, ch = clamp_box_to_video(
                crop_box[0], crop_box[1], crop_box[2], crop_box[3],
                vid_w, vid_h, even=True,
            )
            filter_parts.append(f"[{cur_v_label}]crop={cw}:{ch}:{cx}:{cy}[vcrop]")
            cur_v_label = "vcrop"

        # 7. Resolution Scaling (apply 1080p/720p to shortest side so portrait videos keep full resolution,
        # and always ensure even width/height for yuv420p/H.264 compatibility!)
        if export_resolution == "1080p":
            filter_parts.append(
                f"[{cur_v_label}]scale='if(gt(ih,iw),1080,-2)':'if(gt(ih,iw),-2,1080)':flags=lanczos[vscale]"
            )
            cur_v_label = "vscale"
        elif export_resolution == "720p":
            filter_parts.append(
                f"[{cur_v_label}]scale='if(gt(ih,iw),720,-2)':'if(gt(ih,iw),-2,720)':flags=lanczos[vscale]"
            )
            cur_v_label = "vscale"
        elif not is_gif:
            filter_parts.append(
                f"[{cur_v_label}]scale=trunc(iw/2)*2:trunc(ih/2)*2[veven]"
            )
            cur_v_label = "veven"

        # 8. Final Audio Track (Fade + External Mix/Replace)
        final_a_label = None
        if not is_gif:
            # Process original audio fade
            cur_a_label = None
            if include_orig_audio:
                if audio_fade:
                    fade_d = min(0.5, target_duration / 4.0)
                    fade_out_st = max(0.0, target_duration - fade_d)
                    filter_parts.append(
                        f"[acat_raw]afade=t=in:ss=0:d={fade_d:.2f},afade=t=out:st={fade_out_st:.2f}:d={fade_d:.2f}[afaded]"
                    )
                    cur_a_label = "afaded"
                else:
                    cur_a_label = "acat_raw"

            # External audio input(s)
            ext_a_labels = []
            if has_ext_audio and ext_audio_inputs:
                for c_i, (in_idx, clip) in enumerate(ext_audio_inputs):
                    ea_trim_s = max(0.0, float(clip.get("source_start", clip.get("trim_start", 0.0))))
                    ea_tl_start = map_source_time_to_output(
                        max(0.0, float(clip.get("timeline_start", 0.0))),
                        effective_segments,
                    )
                    avail_dur = max(0.0, target_duration - ea_tl_start)
                    if avail_dur <= 0.01:
                        continue
                    ea_dur = min(avail_dur, max(0.01, float(clip.get("duration", target_duration))))
                    ea_vol = max(0.0, float(clip.get("volume", 1.0)))
                    delay_ms = int(round(max(0.0, ea_tl_start) * 1000.0))
                    a_lbl = f"a_ext_{c_i}"
                    filter_parts.append(
                        f"[{in_idx}:a]atrim=start={ea_trim_s:.3f}:duration={ea_dur:.3f},"
                        f"asetpts=PTS-STARTPTS,volume={ea_vol:.3f},adelay={delay_ms}:all=1,"
                        f"atrim=duration={target_duration:.3f}[{a_lbl}]"
                    )
                    ext_a_labels.append(a_lbl)

            mix_inputs = []
            if cur_a_label and not replace_orig_audio:
                mix_inputs.append(f"[{cur_a_label}]")
            for a_lbl in ext_a_labels:
                mix_inputs.append(f"[{a_lbl}]")

            if len(mix_inputs) > 1:
                norm_inputs = []
                for m_i, raw_ref in enumerate(mix_inputs):
                    raw_name = raw_ref.strip("[]")
                    norm_lbl = f"a_mix_norm_{m_i}"
                    filter_parts.append(
                        f"[{raw_name}]aresample=48000,aformat=channel_layouts=stereo[{norm_lbl}]"
                    )
                    norm_inputs.append(f"[{norm_lbl}]")
                filter_parts.append(
                    f"{''.join(norm_inputs)}amix=inputs={len(norm_inputs)}:duration=longest:dropout_transition=0:normalize=0,"
                    f"atrim=duration={target_duration:.3f}[amixed]"
                )
                final_a_label = "amixed"
            elif len(mix_inputs) == 1:
                single_name = mix_inputs[0].strip("[]")
                if ext_a_labels and not include_orig_audio:
                    filter_parts.append(
                        f"[{single_name}]aresample=48000,aformat=channel_layouts=stereo[amix_single]"
                    )
                    final_a_label = "amix_single"
                else:
                    final_a_label = single_name
            else:
                final_a_label = cur_a_label if (not replace_orig_audio and not mute_original) else None

        # 9. GIF conversion or Final Mapping
        if is_gif:
            filter_parts.append(
                f"[{cur_v_label}]fps=12,scale=min(720\\,iw):-2:flags=lanczos,split[g0][g1];"
                f"[g0]palettegen=stats_mode=diff[gp];"
                f"[g1][gp]paletteuse=dither=bayer:bayer_scale=5[vgif]"
            )
            cur_v_label = "vgif"
        elif use_vaapi:
            filter_parts.append(f"[{cur_v_label}]format=nv12,hwupload[v_vaapi]")
            cur_v_label = "v_vaapi"

        filter_complex_str = ";".join(filter_parts)
        cmd.extend(["-filter_complex", filter_complex_str])
        cmd.extend(["-map", f"[{cur_v_label}]"])

        if final_a_label and not is_gif:
            a_args = enc_profile[1] if enc_profile else ["-c:a", "aac", "-b:a", "192k"]
            cmd.extend(["-map", f"[{final_a_label}]"] + list(a_args))
        else:
            cmd.append("-an")

        if is_gif:
            pass  # gif muxer
        else:
            v_args = enc_profile[0]
            cmd.extend(v_args)
            if use_faststart:
                cmd.extend(["-movflags", "+faststart"])

    # Progress reporting pipe
    cmd.extend(["-progress", "pipe:1", tmp_out])

    proc = None
    stderr_lines = collections.deque(maxlen=100)
    stderr_thread = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            universal_newlines=True,
        )

        def _drain_stderr():
            try:
                if proc.stderr:
                    for err_line in proc.stderr:
                        stderr_lines.append(err_line.rstrip("\r\n"))
            except Exception:
                pass

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        out_time_re = re.compile(r"out_time_us=(\d+)")

        for line in proc.stdout:
            if cancel_event and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    proc.kill()
                if stderr_thread is not None:
                    stderr_thread.join(timeout=0.5)
                if os.path.isfile(tmp_out):
                    try:
                        os.remove(tmp_out)
                    except OSError:
                        pass
                return False, "Export cancelled by user"

            line = line.strip()
            m = out_time_re.match(line)
            if m and progress_callback:
                us = int(m.group(1))
                time_sec = us / 1_000_000.0
                fraction = min(1.0, max(0.0, time_sec / target_duration))
                progress_callback(fraction, time_sec)

        proc.wait()
        if stderr_thread is not None:
            stderr_thread.join(timeout=1.0)

        if proc.stdout:
            try:
                proc.stdout.close()
            except Exception:
                pass

        if proc.stderr:
            try:
                proc.stderr.close()
            except Exception:
                pass

        if proc.returncode != 0:
            err = "\n".join(stderr_lines).strip() or "FFmpeg process failed"
            if os.path.isfile(tmp_out):
                try:
                    os.remove(tmp_out)
                except OSError:
                    pass
            return False, err

        if not os.path.isfile(tmp_out) or os.path.getsize(tmp_out) == 0:
            return False, "Generated output file is missing or empty"

        # Atomic replacement
        os.replace(tmp_out, output_path)

        if progress_callback:
            progress_callback(1.0, target_duration)

        return True, None

    except Exception as exc:
        if proc:
            try:
                proc.terminate()
            except Exception:
                pass
        if os.path.isfile(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass
        return False, str(exc)
