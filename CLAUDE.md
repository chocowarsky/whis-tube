# Claude Code Instructions (`whis-tube`)

Follow the universal instructions in [AGENTS.md](AGENTS.md) and research SOP in [SKILL.md](SKILL.md).

Quick checklist when entering this repository:
1. **Zero-sudo setup (no `sudo` / `apt` / `brew`):** run `python3 bootstrap.py` (and `python3 bootstrap.py --doctor --json`) to auto-install standalone `uv`, `ffmpeg`, `ffprobe`, `.venv` (`yt-dlp[default]`, `yt-dlp-ejs`, `mcp`), key & cookie secret guards, and verify readiness.
2. **Groq API keys:** users paste keys directly into `./keys.json` (hot-reloaded; protected by `chmod 600`, `skip-worktree`, and `.git/hooks/pre-commit`; never print raw `gsk_...` keys). Fallback: `~/.config/groq/keys.json` or `GROQ_API_KEY`.
3. **YouTube cookies onboarding (prevents bot-checks):** check `cookies_configured` & `cookies_downloads_found` from `python3 bootstrap.py --doctor --json` (or `setup_youtube_cookies(action="status")`). If missing, guide the user with `python3 bootstrap.py --cookies-guide` (or `setup_youtube_cookies(action="guide")`) and import safely with `python3 bootstrap.py --import-cookies` (never read, print, or ask users to paste cookie contents into chat).
4. **MCP & CLI:** `.mcp.json` launches `python3 bootstrap.py --serve` automatically; for long streams (`>= 45 min`) or direct terminal usage, run `./.venv/bin/whis-tube --transcribe`, `--scaffold`, `--audit-report`, `--keyframe`, `--info`, `--list-channel`, `--check-quota`, `--cookies-status`, `--cookies-guide`, or `--import-cookies`. Always pass `audit_research_report` before marking any video complete.
