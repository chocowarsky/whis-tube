"""YouTube discovery and non-destructive selection from Whis-Tube transcripts."""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import subprocess
import unicodedata

from .runtime import get_ytdlp_base
from .utils import parse_ts

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")


def search_youtube(query: str, limit: int = 30) -> list[dict]:
    """Return distinct YouTube video candidates, including Shorts, without fetching media."""
    query = query.strip()
    if not query or len(query) > 300 or not query.isprintable():
        raise ValueError("Provide a single printable search query of 1–300 characters.")
    if not 1 <= limit <= 100:
        raise ValueError("Search limit must be 1–100.")
    cmd = get_ytdlp_base() + [
        "--ignore-config", "--flat-playlist", "--skip-download", "--dump-single-json",
        "--encoding", "utf-8", "--", f"ytsearch{limit}:{query}",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=120, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        raise RuntimeError("YouTube search timed out after 120 seconds.") from None
    if result.returncode:
        raise RuntimeError("YouTube search failed. Check network access and yt-dlp configuration.")

    data = json.loads(result.stdout)
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise RuntimeError("Unexpected yt-dlp search response.")
    videos = {}
    for entry in data["entries"]:
        if not isinstance(entry, dict):
            continue
        vid = entry.get("id")
        if not isinstance(vid, str) or not VIDEO_ID.fullmatch(vid) or vid in videos:
            continue
        videos[vid] = {
            "id": vid, "url": f"https://www.youtube.com/watch?v={vid}",
            "title": entry.get("title") or "", "channel": entry.get("channel") or entry.get("uploader") or "",
            "duration": entry.get("duration"), "upload_date": entry.get("upload_date"),
            "live_status": entry.get("live_status"),
        }
        if len(videos) >= limit:
            break
    return list(videos.values())


def _normal(text: str) -> str:
    words = re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold())
    return " ".join(words)


def _range(value: str) -> tuple[float, float]:
    left, _, right = value.partition("-")
    start, end = parse_ts(left), parse_ts(right)
    if start >= end:
        raise ValueError("Each included range must have increasing timestamps.")
    return start, end


def extract_relevant_segments(
    raw_path: str, focus: str, aliases: list[str] | None = None, objectives: list[str] | None = None,
    context: int = 2, include_ranges: list[str] | None = None,
) -> dict:
    """Select name hits, reviewer-supplied intervals and adjacent context. Never infer identity."""
    path = Path(raw_path)
    if not path.name.endswith("_raw.json") or path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular Whis-Tube *_raw.json file.")
    if not 0 <= context <= 20:
        raise ValueError("Context must be 0–20 neighboring segments per side.")
    names = [focus, *(aliases or [])]
    objectives = objectives or []
    if any(not _normal(term) for term in names + objectives):
        raise ValueError("Focus, aliases and objectives must contain words.")
    ranges = [_range(value) for value in include_ranges or []]
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    info = raw.get("info") if isinstance(raw, dict) else None
    vid = info.get("id") if isinstance(info, dict) else None
    if not isinstance(vid, str) or not VIDEO_ID.fullmatch(vid):
        raise ValueError("Invalid transcript info.id.")
    segments = raw.get("segments")
    if not isinstance(segments, list):
        raise ValueError("Missing transcript segments.")
    normalized = []
    for i, item in enumerate(segments):
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            raise ValueError(f"Invalid segment {i}.")
        start, end = item.get("start"), item.get("end")
        if (not all(type(t) in (int, float) and math.isfinite(t) for t in (start, end))
                or not 0 <= start <= end or (i and start < segments[i - 1]["start"])):
            raise ValueError(f"Invalid or unordered timestamps at segment {i}.")
        normalized.append(_normal(item["text"]))

    # Match full phrases, even when Whisper splits a name between adjacent segments.
    terms = {term: f" {_normal(term)} " for term in names + objectives}
    hits = {}
    for i, words in enumerate(normalized):
        text = f" {words} "
        for name in names:
            phrase = terms[name]
            if phrase in text:
                hits.setdefault(i, set()).add(name)
            if i and words and normalized[i - 1] and " " in phrase.strip():
                previous = f" {normalized[i - 1]} "
                if (segments[i]["start"] - segments[i - 1]["end"] <= 2
                        and phrase not in previous and phrase not in text and phrase in previous + words + " "):
                    hits.setdefault(i - 1, set()).add(name)
                    hits.setdefault(i, set()).add(name)
    included = {
        i for i, seg in enumerate(segments)
        if any(seg["start"] < end and seg["end"] > start for start, end in ranges)
    }
    anchors = hits.keys() | included
    selected = set()
    for i in anchors:
        selected.update(range(max(0, i - context), min(len(segments), i + context + 1)))
    url = f"https://www.youtube.com/watch?v={vid}"
    rows = []
    for i in sorted(selected):
        seg = segments[i]
        rows.append({
            "index": i, "start": seg["start"], "end": seg["end"], "text": seg["text"],
            "url": f"{url}&t={int(seg['start'])}s",
            "speaker": seg.get("speaker") or None, "flags": seg.get("flags") or [],
            "matches": sorted(hits.get(i, ())), "in_requested_range": i in included,
            "context_only": i not in anchors,
            "objective_matches": [t for t in objectives if terms[t] in f" {normalized[i]} "],
        })
    return {
        "video_id": vid, "title": info.get("title"), "channel": info.get("channel"), "url": url,
        "focus": focus, "aliases": aliases or [], "objectives": objectives,
        "include_ranges": include_ranges or [], "context": context,
        "total_segments": len(segments), "anchor_count": len(anchors),
        "status": "candidates" if anchors else "no_match", "segments": rows,
    }
