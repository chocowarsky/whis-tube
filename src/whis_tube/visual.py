"""High-speed HD visual frame extraction via HLS range-seek."""

from __future__ import annotations

import logging
import os
import pathlib
import struct
import subprocess
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Tuple

from .config import SCRATCH_DIR
from .runtime import (
    SafePublicRedirectHandler,
    ensure_runtime_binaries,
    format_ytdlp_error,
    get_ytdlp_base,
    is_youtube_auth_error,
    validate_http_url,
    validate_public_http_url,
)
from .utils import fmt_ts, parse_ts, run_command, sanitize_filename

logger = logging.getLogger("whis-tube.visual")

MAX_DASH_SEGMENT_BYTES = 25 * 1024 * 1024
_REMOTE_PROTOCOL_WHITELIST = "https,http,tls,tcp,crypto"


def _parse_sidx_segments(head: bytes, sidx_pos: int, sidx_size: int) -> List[Tuple[float, float, int, int]]:
    """Parse ISO BMFF 'sidx' box (version 0 or 1) into (start_s, end_s, byte_start, byte_end) tuples."""
    if sidx_pos < 0 or sidx_size < 32 or sidx_pos + sidx_size > len(head):
        return []
    p = sidx_pos + 8  # skip size + 'sidx'
    version = head[p]
    p += 4  # version + flags
    p += 4  # reference_ID
    timescale = struct.unpack(">I", head[p : p + 4])[0]
    p += 4
    if timescale <= 0:
        return []
    if version == 0:
        if p + 8 > sidx_pos + sidx_size:
            return []
        earliest_pts, first_offset = struct.unpack(">II", head[p : p + 8])
        p += 8
    else:
        if p + 16 > sidx_pos + sidx_size:
            return []
        earliest_pts, first_offset = struct.unpack(">QQ", head[p : p + 16])
        p += 16
    p += 2  # reserved
    ref_count = struct.unpack(">H", head[p : p + 2])[0]
    p += 2
    if p + ref_count * 12 > sidx_pos + sidx_size:
        return []

    cur_byte = sidx_pos + sidx_size + first_offset
    cur_pts = earliest_pts
    segments: List[Tuple[float, float, int, int]] = []
    for _ in range(ref_count):
        ref_size_raw, sub_dur, _ = struct.unpack(">III", head[p : p + 12])
        p += 12
        seg_size = ref_size_raw & 0x7FFFFFFF
        if seg_size <= 0:
            continue
        t_start = cur_pts / timescale
        t_end = (cur_pts + sub_dur) / timescale
        segments.append((t_start, t_end, cur_byte, cur_byte + seg_size - 1))
        cur_byte += seg_size
        cur_pts += sub_dur
    return segments


def _fetch_http_range(
    url: str,
    start: int,
    end: int,
    timeout: int = 15,
    max_bytes: int = MAX_DASH_SEGMENT_BYTES,
) -> bytes:
    safe_url = validate_public_http_url(url)
    if start < 0 or end < start or (end - start + 1) > max_bytes:
        raise ValueError(f"Invalid or oversized byte range: {start}-{end}")
    req = urllib.request.Request(
        safe_url,
        headers={
            "Range": f"bytes={start}-{end}",
            "User-Agent": "Mozilla/5.0",
        },
    )
    opener = urllib.request.build_opener(SafePublicRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"HTTP range response exceeded {max_bytes} byte cap.")
    return data


def _extract_frame_via_dash_sidx(
    stream_url: str,
    ts_seconds: float,
    target_file: pathlib.Path,
    vid_id: str,
    ts_tag: str,
) -> bool:
    """Fast keyframe extraction for mp4_dash VODs via HTTP Range + ISO BMFF sidx box."""
    tmp_mp4: pathlib.Path | None = None
    try:
        head = _fetch_http_range(stream_url, 0, 16383, timeout=15)
        if b"sidx" not in head or b"moov" not in head:
            return False
        sidx_pos = head.index(b"sidx") - 4
        if sidx_pos < 0 or sidx_pos + 4 > len(head):
            return False
        sidx_size = struct.unpack(">I", head[sidx_pos : sidx_pos + 4])[0]
        if sidx_size < 32 or sidx_size > 2 * 1024 * 1024:
            return False
        if sidx_pos + sidx_size > len(head):
            head = _fetch_http_range(stream_url, 0, sidx_pos + sidx_size + 16, timeout=15)
        init_seg = head[:sidx_pos]
        segments = _parse_sidx_segments(head, sidx_pos, sidx_size)
        if not segments:
            return False

        seg = next((s for s in segments if s[0] <= ts_seconds < s[1]), segments[-1])
        t_start, _t_end, b_start, b_end = seg
        if (b_end - b_start + 1) > MAX_DASH_SEGMENT_BYTES:
            logger.warning(f"DASH segment exceeds {MAX_DASH_SEGMENT_BYTES} bytes; skipping sidx seek.")
            return False
        seg_bytes = _fetch_http_range(stream_url, b_start, b_end, timeout=20)
        SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
        tmp_mp4 = SCRATCH_DIR / f"dash_{vid_id}_{ts_tag}_{os.getpid()}.mp4"
        with open(tmp_mp4, "wb") as fh:
            fh.write(init_seg)
            fh.write(seg_bytes)

        offset_in_seg = max(0.0, ts_seconds - t_start)
        run_command(
            [
                "ffmpeg",
                "-y",
                "-ss",
                f"{offset_in_seg:.3f}",
                "-i",
                str(tmp_mp4),
                "-frames:v",
                "1",
                "-update",
                "1",
                "-q:v",
                "2",
                str(target_file),
                "-loglevel",
                "error",
            ],
            check=False,
            timeout=25,
        )
        return target_file.exists() and target_file.stat().st_size > 0
    except (OSError, ValueError, struct.error, subprocess.TimeoutExpired) as exc:
        logger.debug(f"DASH sidx range-seek skipped/failed: {exc}")
        return False
    finally:
        if tmp_mp4 is not None:
            tmp_mp4.unlink(missing_ok=True)


def format_markdown_embed(target_file: pathlib.Path, ts_formatted: str) -> str:
    """Build SOP-compliant relative Markdown embed snippet for an extracted keyframe."""
    if target_file.parent.name == "frames":
        rel_ref = f"frames/{target_file.name}"
    else:
        rel_ref = target_file.name
    return f"![Visual Evidence: {ts_formatted}]({rel_ref})\n*Timestamp: {ts_formatted}*"


def extract_keyframe(
    url: str,
    timestamp: str,
    output_path: str = "",
    resolution: int = 1080,
) -> Dict[str, Any]:
    """Extract a native 1080p (or 720p) HD keyframe at an exact timecode in seconds.

    Uses direct HLS m3u8 playlist range-seek with ffmpeg for fast extraction (4–7s)
    without downloading full video files or triggering CDN throttling.

    Args:
        url: YouTube video URL.
        timestamp: Timecode string ('HH:MM:SS', 'MM:SS', or seconds).
        output_path: Optional destination image path (.jpg). If directory or empty,
                     automatically generated as '<video_id>_<HHMMSS>.jpg'.
        resolution: Height in pixels (1080 or 720). Defaults to 1080.

    Returns:
        Dict with image_path, timestamp, resolution, and markdown_embed string.
    """
    ensure_runtime_binaries()
    safe_url = validate_http_url(url)
    ts_seconds = parse_ts(timestamp)
    ts_formatted = fmt_ts(ts_seconds)
    ts_tag = ts_formatted.replace(":", "")

    # Validate and clamp resolution
    try:
        res_int = int(resolution)
    except (ValueError, TypeError):
        res_int = 1080
    if res_int <= 0:
        res_int = 1080
    elif res_int > 4320:
        res_int = 4320
    resolution = res_int

    # 1. Resolve direct HLS manifest stream URL via yt-dlp
    format_selector = (
        f"bestvideo[height<={resolution}][protocol^=m3u8]/"
        f"bestvideo[height<={resolution}]/"
        f"232/bestvideo"
    )
    ytdlp_base = get_ytdlp_base()
    cmd_resolve = ytdlp_base + ["-f", format_selector, "-g", "--", safe_url]
    res_url = run_command(cmd_resolve, check=False, timeout=60)
    if (res_url.returncode != 0 or not res_url.stdout.strip()) and not is_youtube_auth_error(res_url.stderr or ""):
        # Fallback to general bestvideo selector
        cmd_resolve_fb = ytdlp_base + ["-f", "bestvideo/best", "-g", "--", safe_url]
        res_url = run_command(cmd_resolve_fb, check=False, timeout=60)

    if (res_url.returncode != 0 or not res_url.stdout.strip()) and not is_youtube_auth_error(res_url.stderr or ""):
        # Fallback to general best format selector
        cmd_resolve_best = ytdlp_base + ["-g", "--", safe_url]
        res_url = run_command(cmd_resolve_best, check=False, timeout=60)

    lines = [line.strip() for line in (res_url.stdout or "").strip().splitlines() if line.strip()]
    stream_url = lines[0] if lines else ""
    if not stream_url and is_youtube_auth_error(res_url.stderr or ""):
        raise RuntimeError(
            format_ytdlp_error(
                RuntimeError(f"Failed to resolve stream URL for {safe_url}"),
                res_url.stderr or "",
            )
        )
    if stream_url:
        try:
            stream_url = validate_public_http_url(stream_url)
        except ValueError as sec_exc:
            logger.warning(f"Rejected unsafe resolved stream URL: {sec_exc}")
            stream_url = ""

    # Extract video ID for clean naming
    cmd_id = ytdlp_base + ["--get-id", "--", safe_url]
    res_id = run_command(cmd_id, check=False, timeout=60)
    raw_id = res_id.stdout.strip() if res_id.returncode == 0 and res_id.stdout.strip() else "video"
    vid_id = sanitize_filename(raw_id)

    # 2. Determine target file path
    default_name = f"{vid_id}_{ts_tag}.jpg"
    if not output_path:
        out_dir = pathlib.Path("frames")
        out_dir.mkdir(parents=True, exist_ok=True)
        target_file = out_dir / default_name
    else:
        target = pathlib.Path(output_path)
        if target.is_dir() or output_path.endswith(("/", "\\")):
            target.mkdir(parents=True, exist_ok=True)
            target_file = target / default_name
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target_file = target

    if target_file.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink path: {target_file}")
    target_abs = str(target_file.resolve())

    # 3. Fast extraction: DASH sidx byte-range seek for mp4_dash VODs, else HLS range-seek
    reconnect_args = [
        "-reconnect",
        "1",
        "-reconnect_at_eof",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "5",
    ]

    if stream_url and "m3u8" not in stream_url.lower():
        if _extract_frame_via_dash_sidx(stream_url, ts_seconds, pathlib.Path(target_abs), vid_id, ts_tag):
            logger.info(f"Extracted frame at {ts_formatted} via DASH sidx byte-range seek.")

    if stream_url and (not target_file.exists() or target_file.stat().st_size == 0):
        cmd_ffmpeg = [
            "ffmpeg",
            "-y",
            "-protocol_whitelist",
            _REMOTE_PROTOCOL_WHITELIST,
            *reconnect_args,
            "-ss",
            ts_formatted,
            "-i",
            stream_url,
            "-frames:v",
            "1",
            "-update",
            "1",
            "-q:v",
            "2",
            target_abs,
            "-loglevel",
            "error",
        ]
        try:
            res_ffmpeg = run_command(cmd_ffmpeg, check=False, timeout=30)
            ff_ok = res_ffmpeg.returncode == 0
        except subprocess.TimeoutExpired:
            logger.warning(f"ffmpeg direct pre-seek timed out at {ts_formatted}; retrying post-seek.")
            ff_ok = False
        if not ff_ok or not target_file.exists() or target_file.stat().st_size == 0:
            # Retry with timestamp placed after -i (handles HLS stream discontinuities)
            cmd_ffmpeg_retry = [
                "ffmpeg",
                "-y",
                "-protocol_whitelist",
                _REMOTE_PROTOCOL_WHITELIST,
                *reconnect_args,
                "-i",
                stream_url,
                "-ss",
                ts_formatted,
                "-frames:v",
                "1",
                "-update",
                "1",
                "-q:v",
                "2",
                target_abs,
                "-loglevel",
                "error",
            ]
            try:
                run_command(cmd_ffmpeg_retry, check=False, timeout=30)
            except subprocess.TimeoutExpired:
                logger.warning(f"ffmpeg post-seek timed out at {ts_formatted}.")

    # 4. Fallback 3: yt-dlp section download if direct stream seek failed or stream_url is empty
    clip_stderr = ""
    if not target_file.exists() or target_file.stat().st_size == 0:
        logger.info(f"Direct stream seek failed; falling back to yt-dlp section download for {url} at {ts_formatted}...")
        clip_start = max(0.0, ts_seconds - 1.0)
        clip_end = ts_seconds + 3.0
        clip_dir = SCRATCH_DIR
        clip_dir.mkdir(parents=True, exist_ok=True)
        clip_path = clip_dir / f"clip_{vid_id}_{ts_tag}_{os.getpid()}.mp4"
        try:
            cmd_clip = ytdlp_base + [
                "--download-sections",
                f"*{clip_start:.2f}-{clip_end:.2f}",
                "-f",
                f"bestvideo[height<={resolution}]/bestvideo/best",
                "-o",
                str(clip_path),
                "--force-overwrites",
                "--",
                safe_url,
            ]
            try:
                res_clip = run_command(cmd_clip, check=False, timeout=45)
                clip_stderr = res_clip.stderr or ""
            except subprocess.TimeoutExpired:
                logger.warning(f"yt-dlp section download timed out at {ts_formatted}.")
            if clip_path.exists() and clip_path.stat().st_size > 0:
                seek_offset = ts_seconds - clip_start
                cmd_clip_ffmpeg = [
                    "ffmpeg",
                    "-y",
                    "-ss",
                    f"{seek_offset:.3f}",
                    "-i",
                    str(clip_path),
                    "-frames:v",
                    "1",
                    "-update",
                    "1",
                    "-q:v",
                    "2",
                    target_abs,
                    "-loglevel",
                    "error",
                ]
                run_command(cmd_clip_ffmpeg, check=False, timeout=25)
        finally:
            clip_path.unlink(missing_ok=True)

    if not target_file.exists() or target_file.stat().st_size == 0:
        target_file.unlink(missing_ok=True)
        err_stderr = "\n".join(part for part in (res_url.stderr or "", clip_stderr) if part).strip()
        if is_youtube_auth_error(err_stderr):
            raise RuntimeError(
                format_ytdlp_error(
                    RuntimeError(f"Failed to extract frame at {ts_formatted} from {url}"),
                    err_stderr,
                )
            )
        raise RuntimeError(f"Failed to extract frame at {ts_formatted} from {url}")

    # Inspect dimensions
    probe = run_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=s=x:p=0",
            target_abs,
        ],
        check=False,
        timeout=30,
    )
    dim_str = probe.stdout.strip() if probe.returncode == 0 else f"?x{resolution}"

    return {
        "status": "success",
        "video_id": vid_id,
        "timestamp": ts_formatted,
        "seconds": ts_seconds,
        "dimensions": dim_str,
        "image_path": str(target_file.resolve()),
        "markdown_embed": format_markdown_embed(target_file, ts_formatted),
    }
