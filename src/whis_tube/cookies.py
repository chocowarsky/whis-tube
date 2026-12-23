"""Stdlib-only shared utilities for binary checks, URL/SSRF validation, and YouTube cookies onboarding.

Kept strictly free of third-party imports so both `bootstrap.py` (pre-venv) and
the `whis_tube` package share a single source of truth with zero code duplication.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import pathlib
import platform
import shutil
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("whis-tube.cookies")

MAX_COOKIES_BYTES = 5 * 1024 * 1024
_NAT64_PREFIX = b"\x00\x64\xff\x9b" + b"\x00" * 8
_V4_COMPAT_PREFIX = b"\x00" * 12

_AUTH_ERROR_MARKERS = (
    "sign in to confirm you",
    "not a bot",
    "--cookies-from-browser",
    "--cookies for the authentication",
    "confirm your age",
    "this video is age-restricted",
    "n challenge solving failed",
    "no supported javascript runtime",
)


def _exe_name(base: str) -> str:
    return f"{base}.exe" if os.name == "nt" else base


def is_working_binary(
    path_or_name: str | pathlib.Path,
    bin_dir: Optional[pathlib.Path] = None,
    version_arg: str = "--version",
) -> Optional[pathlib.Path]:
    """Return resolved Path if executable exists (ignoring broken symlinks) and passes version check."""
    raw = str(path_or_name)
    candidates: List[pathlib.Path] = []

    if isinstance(path_or_name, pathlib.Path) or os.sep in raw or (os.altsep and os.altsep in raw):
        candidates.append(pathlib.Path(raw))
    else:
        if bin_dir is not None:
            local_bin_candidate = bin_dir / _exe_name(raw)
            if local_bin_candidate.exists():
                candidates.append(local_bin_candidate)
        found = shutil.which(raw)
        if found:
            candidates.append(pathlib.Path(found))

    for cand in candidates:
        try:
            if not cand.exists() or not cand.is_file():
                continue
            if os.name != "nt" and not os.access(cand, os.X_OK):
                continue
            res = subprocess.run(
                [str(cand), version_arg],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if res.returncode == 0:
                return cand.resolve()
        except Exception:
            continue
    return None


def validate_http_url(url: str) -> str:
    """Validate that a user-supplied URL is a clean http(s) URL (no flags, control chars, or file://)."""
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("URL must not be empty.")
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise ValueError("URL contains invalid control characters.")
    if cleaned.startswith("-"):
        raise ValueError("URL must not start with '-'.")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported or invalid URL scheme (only http/https allowed): {cleaned[:80]}")
    return cleaned


def _is_non_routable_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if an IP address is private, special-use, or otherwise non-public."""
    return (
        not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _extract_embedded_ipv4(addr: ipaddress.IPv6Address) -> Optional[ipaddress.IPv4Address]:
    """Extract embedded IPv4 address from mapped, 6to4, NAT64, or deprecated v4-compatible IPv6."""
    if addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    if addr.sixtofour is not None:
        return addr.sixtofour
    raw = addr.packed
    if raw[:12] in (_NAT64_PREFIX, _V4_COMPAT_PREFIX):
        return ipaddress.IPv4Address(raw[12:])
    return None


def _is_public_ip_obj(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True only when an IPv4/IPv6 address object is globally routable and non-reserved."""
    if isinstance(addr, ipaddress.IPv4Address):
        # Block RFC 6598 shared/CGNAT space (first octet 100, second octet 64..127)
        if addr.packed[0] == 100 and 64 <= addr.packed[1] <= 127:
            return False
        return not _is_non_routable_ip(addr)
    if addr.teredo is not None:
        server_ip, client_ip = addr.teredo
        return _is_public_ip_obj(server_ip) and _is_public_ip_obj(client_ip)
    embedded_v4 = _extract_embedded_ipv4(addr)
    if embedded_v4 is not None:
        return _is_public_ip_obj(embedded_v4)
    return not _is_non_routable_ip(addr)


def _is_global_ip_str(ip_str: str) -> bool:
    """Return True only when an IPv4/IPv6 address string represents a globally routable public IP."""
    return _is_public_ip_obj(ipaddress.ip_address(ip_str))


def validate_public_http_url(url: str, https_only: bool = False) -> str:
    """Validate http(s) URL and block localhost, private, link-local (IMDS), CGNAT, or reserved destinations."""
    cleaned = validate_http_url(url)
    parsed = urllib.parse.urlparse(cleaned)
    if https_only and parsed.scheme.lower() != "https":
        raise ValueError("Only HTTPS URLs are allowed.")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("URL is missing a valid hostname.")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError(f"Blocked non-public hostname: {host}")

    # Direct IP literal check (handles IPv4, IPv6, IPv4-mapped, 6to4, and Teredo)
    try:
        if not _is_global_ip_str(host):
            raise ValueError(f"Blocked non-public IP address: {host}")
        return cleaned
    except ValueError as ip_exc:
        if "Blocked non-public IP" in str(ip_exc):
            raise

    # Resolve DNS and ensure every resolved address is globally routable
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Failed to resolve hostname '{host}': {exc}") from exc

    if not infos:
        raise ValueError(f"Hostname '{host}' did not resolve to any IP address.")

    for info in infos:
        sockaddr = info[4]
        ip_str = sockaddr[0]
        if not _is_global_ip_str(ip_str):
            raise ValueError(f"Hostname '{host}' resolves to a non-public IP address ({ip_str}).")
    return cleaned


class SafePublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every HTTP redirect target against public-IP (and optional HTTPS-only) SSRF rules."""

    def __init__(self, https_only: bool = False) -> None:
        super().__init__()
        self._https_only = https_only

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        validate_public_http_url(newurl, https_only=self._https_only)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def safe_existing_file_size(path: pathlib.Path) -> int:
    """Return file size if path is an existing non-symlink regular file, else 0."""
    try:
        if path.is_symlink() or not path.is_file():
            return 0
        return path.stat().st_size
    except OSError:
        return 0


def sanitize_cli_option_value(value: str, label: str = "option") -> Optional[str]:
    """Reject env-supplied CLI option values starting with '-' or containing whitespace/control chars."""
    cleaned = str(value or "").strip()
    if not cleaned:
        return None
    if cleaned.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        logger.warning(f"Ignoring unsafe {label} value (flag/control characters rejected).")
        return None
    return cleaned


def get_default_cookies_path() -> pathlib.Path:
    """Return the platform-appropriate default path for an exported YouTube cookies.txt file."""
    if os.name == "nt":
        base = pathlib.Path(
            os.environ.get("LOCALAPPDATA", str(pathlib.Path.home() / "AppData" / "Local"))
        )
        return base / "whis-tube" / "cookies.txt"
    return pathlib.Path.home() / ".config" / "whis-tube" / "cookies.txt"


def detect_js_runtime() -> Tuple[Optional[str], str]:
    """Detect configured or installed JavaScript runtime for yt-dlp EJS challenge solving."""
    raw_env = os.environ.get("YTDLP_JS_RUNTIMES", "").strip()
    if raw_env:
        if raw_env.lower() in ("none", "off"):
            return None, "disabled"
        safe_rt = sanitize_cli_option_value(raw_env, "YTDLP_JS_RUNTIMES")
        if safe_rt:
            return safe_rt, "env:YTDLP_JS_RUNTIMES"
        return None, "invalid"
    for rt in ("deno", "node", "bun"):
        if shutil.which(rt):
            return rt, "auto"
    return None, "missing"


def validate_netscape_cookies_file(path: pathlib.Path) -> Tuple[bool, bool, int]:
    """Validate Netscape cookies.txt structure without exposing any cookie values.

    Rejects symlinks, non-files, empty files, and files > 5 MB.
    Returns (valid_format, has_youtube_domain, size_bytes).
    """
    try:
        if path.is_symlink() or not path.exists() or not path.is_file():
            return False, False, 0
        size = path.stat().st_size
    except OSError:
        return False, False, 0
    if size <= 0 or size > MAX_COOKIES_BYTES:
        return False, False, size

    valid_row_count = 0
    has_youtube = False
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = raw_line.rstrip("\r\n").split("\t")
                if len(parts) >= 7:
                    domain, flag, cookie_path, secure, expiry = (
                        parts[0],
                        parts[1],
                        parts[2],
                        parts[3],
                        parts[4],
                    )
                    if (
                        flag.upper() in ("TRUE", "FALSE")
                        and secure.upper() in ("TRUE", "FALSE")
                        and (expiry.isdigit() or expiry == "")
                        and cookie_path.startswith("/")
                    ):
                        valid_row_count += 1
                        clean_dom = domain.lower().lstrip(".")
                        if clean_dom in ("youtube.com", "google.com") or clean_dom.endswith((".youtube.com", ".google.com")):
                            has_youtube = True
    except OSError:
        return False, False, size

    valid_format = valid_row_count > 0
    return valid_format, has_youtube, size


def find_exported_cookie_downloads(
    downloads_dir: Optional[pathlib.Path] = None,
    limit: int = 5,
) -> List[pathlib.Path]:
    """Scan Downloads non-recursively for exported regular *cookie*.txt files (newest first)."""
    d_dir = downloads_dir if downloads_dir is not None else (pathlib.Path.home() / "Downloads")
    if not d_dir.is_dir():
        return []
    candidates: List[Tuple[bool, float, pathlib.Path]] = []
    try:
        for entry in d_dir.iterdir():
            if entry.is_symlink() or not entry.is_file():
                continue
            name_low = entry.name.lower()
            if name_low.endswith(".txt") and "cookie" in name_low:
                try:
                    mtime = entry.stat().st_mtime
                except OSError:
                    mtime = 0.0
                candidates.append(("youtube" in name_low, mtime, entry))
    except OSError:
        return []
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in candidates[:limit]]


def inspect_youtube_cookies(
    repo_root: Optional[pathlib.Path] = None,
    downloads_dir: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Return metadata-only YouTube cookie & JS runtime readiness (never exposes cookie contents)."""
    default_target = get_default_cookies_path()
    js_rt, js_src = detect_js_runtime()
    downloads = [str(p) for p in find_exported_cookie_downloads(downloads_dir=downloads_dir)]

    cookies_file_env = os.environ.get("YTDLP_COOKIES_FILE", "").strip()
    cookies_browser_env = sanitize_cli_option_value(
        os.environ.get("YTDLP_COOKIES_FROM_BROWSER", ""),
        "YTDLP_COOKIES_FROM_BROWSER",
    )

    configured = False
    mode = "none"
    source = "none"
    chosen_path: Optional[str] = None
    chosen_browser: Optional[str] = None
    valid_format = False
    has_youtube = False
    size_bytes = 0

    if cookies_file_env and not any(ch in cookies_file_env for ch in ("\r", "\n", "\x00")):
        cf_path = pathlib.Path(cookies_file_env).expanduser()
        valid_format, has_youtube, size_bytes = validate_netscape_cookies_file(cf_path)
        configured = safe_existing_file_size(cf_path) > 0
        mode = "file"
        source = "env:YTDLP_COOKIES_FILE"
        chosen_path = str(cf_path)
    elif cookies_browser_env:
        configured = True
        mode = "browser"
        source = "env:YTDLP_COOKIES_FROM_BROWSER"
        chosen_browser = cookies_browser_env
        valid_format = True
        has_youtube = True
    else:
        search_targets: List[Tuple[str, pathlib.Path]] = [("default", default_target)]
        if repo_root is not None:
            search_targets.append(("repo", repo_root / "cookies.txt"))
        for label, cand in search_targets:
            if safe_existing_file_size(cand) > 0:
                valid_format, has_youtube, size_bytes = validate_netscape_cookies_file(cand)
                configured = True
                mode = "file"
                source = label
                chosen_path = str(cand)
                break

    return {
        "configured": configured,
        "mode": mode,
        "source": source,
        "path": chosen_path,
        "browser": chosen_browser,
        "valid_format": valid_format,
        "has_youtube_domain": has_youtube,
        "size_bytes": size_bytes,
        "default_target": str(default_target),
        "candidate_downloads": downloads,
        "js_runtime": js_rt,
        "js_runtime_source": js_src,
    }


def import_cookies_file(
    source_path: str = "",
    move: bool = True,
    target_path: Optional[pathlib.Path] = None,
    downloads_dir: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Safely validate and atomically import an exported Netscape YouTube cookies.txt file."""
    src: Optional[pathlib.Path] = None
    if source_path and source_path.strip():
        src = pathlib.Path(source_path.strip()).expanduser()
        if src.is_symlink():
            raise ValueError(f"Refusing to import symlink cookies path: {src}")
        if not src.is_file():
            raise FileNotFoundError(f"Cookies file not found: {src}")
    else:
        candidates = find_exported_cookie_downloads(downloads_dir=downloads_dir)
        for cand in candidates:
            ok, has_yt, _ = validate_netscape_cookies_file(cand)
            if ok and has_yt:
                src = cand
                break
        if src is None:
            if candidates:
                raise ValueError(
                    f"Found {candidates[0]}, but it is not a valid Netscape YouTube cookies.txt file. "
                    "Export cookies via 'Get cookies.txt LOCALLY' in Netscape format (do not save robots.txt text)."
                )
            raise FileNotFoundError(
                "No exported *cookie*.txt file found in Downloads. "
                "Run `python3 bootstrap.py --cookies-guide` or `setup_youtube_cookies(action='guide')` first."
            )

    valid_format, has_youtube, size_bytes = validate_netscape_cookies_file(src)
    if not valid_format:
        raise ValueError(
            f"File is not in valid Netscape cookies.txt format: {src.name} ({size_bytes} bytes). "
            "Export using 'Get cookies.txt LOCALLY' (Netscape format), not the robots.txt page text."
        )
    if not has_youtube:
        raise ValueError(
            f"File does not appear to contain youtube.com/google.com cookies: {src.name}. "
            "Make sure you export while signed in on https://www.youtube.com/robots.txt."
        )

    dest = target_path if target_path is not None else get_default_cookies_path()
    if dest.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink target path: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    src_resolved = src.resolve()
    dest_resolved = dest.resolve()

    moved = False
    if src_resolved != dest_resolved:
        with open(src_resolved, "rb") as in_fh:
            data = in_fh.read(MAX_COOKIES_BYTES + 1)
        if not data or len(data) > MAX_COOKIES_BYTES:
            raise ValueError(
                f"Cookies file size is invalid or exceeds {MAX_COOKIES_BYTES} byte limit: {src.name}"
            )
        tmp_path = dest_resolved.with_name(f".{dest_resolved.name}.{os.getpid()}.{time.time_ns()}.tmp")
        fd = os.open(str(tmp_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "wb") as out_fh:
                out_fh.write(data)
            os.replace(tmp_path, dest_resolved)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        if move:
            src_resolved.unlink(missing_ok=True)
            moved = True

    if os.name != "nt":
        try:
            os.chmod(dest_resolved, 0o600)
        except OSError:
            pass

    return {
        "status": "imported",
        "source_path": str(src_resolved),
        "target_path": str(dest_resolved),
        "moved": moved,
        "size_bytes": dest_resolved.stat().st_size,
        "has_youtube_domain": has_youtube,
    }


def format_youtube_cookies_guide(platform_name: Optional[str] = None) -> str:
    """Return a concise OS-aware step-by-step guide to connect YouTube cookies safely."""
    sys_name = (platform_name or platform.system()).lower()
    target = get_default_cookies_path()
    if "win" in sys_name:
        os_note = (
            "On Windows, `--cookies-from-browser chrome/edge` frequently fails due to App-Bound cookie "
            "encryption. Exporting a Netscape `cookies.txt` file is the most reliable method."
        )
    elif "darwin" in sys_name:
        os_note = (
            "On macOS, exporting `cookies.txt` works universally without Keychain prompts "
            "(or use Firefox directly via `YTDLP_COOKIES_FROM_BROWSER=firefox`)."
        )
    else:
        os_note = (
            "On Linux, exporting `cookies.txt` works everywhere including headless servers "
            "(or use Firefox directly via `YTDLP_COOKIES_FROM_BROWSER=firefox`)."
        )

    return (
        "### YouTube Cookies Setup Guide (Avoid Bot-Check / Sign-In Gates)\n\n"
        f"{os_note}\n\n"
        "**Recommended Method (Export Netscape `cookies.txt` — ~1 minute):**\n"
        "1. Install **Get cookies.txt LOCALLY** (Chrome/Edge/Brave) or **cookies.txt** (Firefox), "
        "and enable **Allow in Incognito / Private** in extension settings.\n"
        "2. Open an **Incognito / Private** browser window and sign in to YouTube "
        "(a secondary/dedicated Google account is recommended).\n"
        "3. In that same Incognito tab, open `https://www.youtube.com/robots.txt` "
        "(do **not** copy the page text — this tab simply anchors the domain so YouTube won't rotate your cookies).\n"
        "4. Click the extension → export in **Netscape** format (`www.youtube.com_cookies.txt`), "
        "then **close the Incognito window** (do **not** click Logout).\n"
        "5. Import safely with one command:\n"
        "   - CLI: `python3 bootstrap.py --import-cookies` (or `./.venv/bin/whis-tube --import-cookies`)\n"
        "   - MCP: `setup_youtube_cookies(action=\"import\")`\n"
        f"   - Manual target: `{target}`\n\n"
        "**Alternative (Firefox Only — No Export Needed):**\n"
        "- Sign in to YouTube in Firefox, then set `YTDLP_COOKIES_FROM_BROWSER=firefox` in `.env`.\n\n"
        "**Security Rules:**\n"
        "- **NEVER** paste cookie file contents into chat or commit `cookies.txt` to git.\n"
        "- Whis-tube keeps cookies outside the repo by default (`chmod 600` on macOS/Linux) and blocks "
        "cookie files in `.gitignore` and `.git/hooks/pre-commit`."
    )


def is_youtube_auth_error(text: str) -> bool:
    """Return True if yt-dlp stderr indicates a YouTube bot check, sign-in, age, or JS challenge error."""
    low = (text or "").lower()
    return any(marker in low for marker in _AUTH_ERROR_MARKERS)


def format_ytdlp_error(
    exc: Exception,
    stderr: str = "",
    repo_root: Optional[pathlib.Path] = None,
) -> str:
    """Format a yt-dlp error with actionable YouTube cookies / JS runtime guidance when relevant."""
    tail = "\n".join((stderr or "").strip().splitlines()[-8:]).strip()
    base_msg = str(exc).strip() or "yt-dlp command failed"
    combined = f"{base_msg}\n{stderr or ''}"
    if is_youtube_auth_error(combined):
        status = inspect_youtube_cookies(repo_root=repo_root)
        cookie_state = (
            f"configured ({status['mode']}: {status['path'] or status['browser']})"
            if status["configured"]
            else "NOT configured"
        )
        js_state = status["js_runtime"] or "MISSING"
        hint = (
            "YouTube requested authentication / bot verification or JS challenge solving.\n"
            f"- Current YouTube Cookies: {cookie_state}\n"
            f"- Current JS Runtime: {js_state}\n"
        )
        if status["candidate_downloads"]:
            hint += (
                f"- Detected exported cookie file in Downloads: `{status['candidate_downloads'][0]}`\n"
                "- Next step: run `setup_youtube_cookies(action=\"import\")` or `python3 bootstrap.py --import-cookies`.\n"
            )
        elif status["configured"]:
            hint += (
                "- Next step: your configured cookies may be expired, rotated, or invalid for this IP. "
                "Re-export fresh cookies via `setup_youtube_cookies(action=\"guide\")` or "
                "`python3 bootstrap.py --cookies-guide` (never paste cookie contents into chat).\n"
            )
        else:
            hint += (
                "- Next step: run `setup_youtube_cookies(action=\"guide\")` or `python3 bootstrap.py --cookies-guide` "
                "to export your own YouTube cookies safely (never paste cookie contents into chat).\n"
            )
        if "n challenge" in combined.lower() or "javascript runtime" in combined.lower():
            hint += (
                "- JS challenge hint: install Node.js/Deno and ensure `yt-dlp[default]` (`yt-dlp-ejs`) is up to date "
                "(`uv pip install -U \"yt-dlp[default]\"`).\n"
            )
        if tail:
            return f"{base_msg}\n{hint}\nyt-dlp stderr:\n{tail}"
        return f"{base_msg}\n{hint}"
    return f"{base_msg}\n{tail}" if tail else base_msg
