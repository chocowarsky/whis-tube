"""Self-healing runtime path, yt-dlp module resolution, and static binary provisioning."""

from __future__ import annotations

import importlib.util
import os
import pathlib
import shutil
import sys
import threading
from typing import Any, Dict, List, Optional, Tuple

from .cookies import (
    MAX_COOKIES_BYTES,
    SafePublicRedirectHandler,
    detect_js_runtime,
    find_exported_cookie_downloads,
    format_youtube_cookies_guide,
    format_ytdlp_error as _format_ytdlp_error,
    get_default_cookies_path,
    import_cookies_file,
    inspect_youtube_cookies as _inspect_youtube_cookies,
    is_working_binary,
    is_youtube_auth_error,
    safe_existing_file_size,
    sanitize_cli_option_value,
    validate_http_url,
    validate_netscape_cookies_file,
    validate_public_http_url,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BIN_DIR = REPO_ROOT / ".bin"

_BINARY_LOCK = threading.Lock()
_CACHED_BINARIES: Optional[Tuple[pathlib.Path, pathlib.Path]] = None


def configure_runtime_path() -> None:
    """Ensure local .bin, active venv bin, and ~/.local/bin are prioritized on PATH."""
    venv_bin = REPO_ROOT / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    candidates = [
        BIN_DIR,
        venv_bin,
        pathlib.Path(sys.executable).resolve().parent,
        pathlib.Path.home() / ".local" / "bin",
    ]
    current = os.environ.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]

    # Insert in reverse so earlier entries in candidates have highest precedence
    for directory in reversed(candidates):
        if directory.is_dir():
            dir_str = str(directory)
            if dir_str in parts:
                parts.remove(dir_str)
            parts.insert(0, dir_str)

    os.environ["PATH"] = os.pathsep.join(parts)


def inspect_youtube_cookies(downloads_dir: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    """Return metadata-only YouTube cookie & JS runtime readiness (never exposes cookie contents)."""
    return _inspect_youtube_cookies(repo_root=REPO_ROOT, downloads_dir=downloads_dir)


def format_ytdlp_error(exc: Exception, stderr: str = "") -> str:
    """Format a yt-dlp error with actionable YouTube cookies / JS runtime guidance when relevant."""
    return _format_ytdlp_error(exc, stderr=stderr, repo_root=REPO_ROOT)


def _default_cookies_path() -> pathlib.Path:
    return get_default_cookies_path()


def get_ytdlp_base() -> List[str]:
    """Prefer in-environment `python -m yt_dlp` with optional JS runtime and cookies."""
    if importlib.util.find_spec("yt_dlp") is not None:
        cmd: List[str] = [sys.executable, "-m", "yt_dlp", "--no-playlist"]
    else:
        exe = shutil.which("yt-dlp") or "yt-dlp"
        cmd = [exe, "--no-playlist"]

    # Optional JS runtime configuration for yt-dlp (deno is enabled by default in yt-dlp)
    js_rt, js_src = detect_js_runtime()
    if js_rt and (js_src.startswith("env:") or js_rt != "deno"):
        cmd.extend(["--js-runtimes", js_rt])

    # Optional cookies configuration (explicit env overrides default file discovery)
    cookies_file = os.environ.get("YTDLP_COOKIES_FILE", "").strip()
    cookies_browser = sanitize_cli_option_value(
        os.environ.get("YTDLP_COOKIES_FROM_BROWSER", ""),
        "YTDLP_COOKIES_FROM_BROWSER",
    )
    if cookies_file and not any(ch in cookies_file for ch in ("\r", "\n", "\x00")):
        cf_path = pathlib.Path(cookies_file).expanduser()
        if safe_existing_file_size(cf_path) > 0:
            cmd.extend(["--cookies", str(cf_path.resolve())])
    elif cookies_browser:
        cmd.extend(["--cookies-from-browser", cookies_browser])
    else:
        for cand in (get_default_cookies_path(), REPO_ROOT / "cookies.txt"):
            if safe_existing_file_size(cand) > 0:
                cmd.extend(["--cookies", str(cand.resolve())])
                break

    return cmd


def is_binary_working(name: str, version_arg: str = "-version") -> Optional[pathlib.Path]:
    """Verify binary exists (ignoring broken symlinks) and exits 0 on version probe."""
    return is_working_binary(name, bin_dir=BIN_DIR, version_arg=version_arg)


def ensure_runtime_binaries(quiet: bool = True) -> Tuple[pathlib.Path, pathlib.Path]:
    """Guarantee working ffmpeg & ffprobe binaries, auto-bootstrapping zero-sudo if needed."""
    global _CACHED_BINARIES
    with _BINARY_LOCK:
        if _CACHED_BINARIES is not None:
            ff_cached, fp_cached = _CACHED_BINARIES
            if ff_cached.exists() and fp_cached.exists():
                return ff_cached, fp_cached

        configure_runtime_path()
        ff = is_binary_working("ffmpeg", "-version")
        fp = is_binary_working("ffprobe", "-version")

        if not (ff and fp):
            bootstrap_path = REPO_ROOT / "bootstrap.py"
            if bootstrap_path.is_file():
                spec = importlib.util.spec_from_file_location("whis_tube_bootstrap", bootstrap_path)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    mod.ensure_ffmpeg(quiet=quiet)
                    configure_runtime_path()
                    ff = is_binary_working("ffmpeg", "-version")
                    fp = is_binary_working("ffprobe", "-version")

        if not (ff and fp):
            raise RuntimeError(
                "ffmpeg and ffprobe are required but missing or broken. "
                f"Run 'python3 {REPO_ROOT / 'bootstrap.py'}' to install standalone binaries without sudo."
            )

        _CACHED_BINARIES = (ff, fp)
        return ff, fp


__all__ = [
    "BIN_DIR",
    "MAX_COOKIES_BYTES",
    "REPO_ROOT",
    "SafePublicRedirectHandler",
    "configure_runtime_path",
    "detect_js_runtime",
    "ensure_runtime_binaries",
    "find_exported_cookie_downloads",
    "format_youtube_cookies_guide",
    "format_ytdlp_error",
    "get_default_cookies_path",
    "get_ytdlp_base",
    "import_cookies_file",
    "inspect_youtube_cookies",
    "is_binary_working",
    "is_youtube_auth_error",
    "safe_existing_file_size",
    "validate_http_url",
    "validate_netscape_cookies_file",
    "validate_public_http_url",
]
