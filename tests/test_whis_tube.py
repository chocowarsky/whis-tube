"""Unit & compliance tests for whis-tube v1.3.0 (stdlib unittest + pytest compatible)."""

from __future__ import annotations

import inspect
import importlib.util
import io
import json
import os
import pathlib
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from unittest import mock

from whis_tube.audio import (
    _acquire_video_lock,
    _is_pid_alive,
    _load_fresh_completed_result,
    _resolve_confined_path,
    download_audio,
)
from whis_tube.audit import (
    _check_frames,
    _detect_duration_seconds,
    _find_missing_sections,
    _parse_catalog_rows,
    _resolve_transcript_paths,
    audit_research_report,
    format_audit_result,
    scaffold_channel_workspace,
)
from whis_tube.code_switch import is_hallucination_segment, is_prompt_echo_segment
from whis_tube.runtime import (
    REPO_ROOT,
    detect_js_runtime,
    format_youtube_cookies_guide,
    format_ytdlp_error,
    get_ytdlp_base,
    import_cookies_file,
    inspect_youtube_cookies,
    is_youtube_auth_error,
    validate_http_url,
    validate_netscape_cookies_file,
    validate_public_http_url,
)
from whis_tube.groq_pool import KeyPool
from whis_tube.utils import (
    classify_asset_type,
    format_catalog_duration,
    list_channel_videos,
    parse_ts,
    sanitize_filename,
    slugify_channel,
)
from whis_tube.visual import _parse_sidx_segments, extract_keyframe, format_markdown_embed


class TestUtilsAndVisual(unittest.TestCase):
    def test_slugify_and_sanitize(self) -> None:
        self.assertEqual(slugify_channel("Micro Macro"), "micro-macro")
        self.assertEqual(slugify_channel("@Ternak Uang!"), "ternak-uang")
        self.assertEqual(
            sanitize_filename("Mic Mac Liveshow - Episode 4 (Live)"),
            "Mic_Mac_Liveshow_-_Episode_4_Live",
        )

    def test_classify_asset_type_and_duration(self) -> None:
        self.assertEqual(classify_asset_type("was_live"), "livestreams")
        self.assertEqual(classify_asset_type("not_live"), "videos")
        self.assertEqual(classify_asset_type(None), "videos")
        self.assertEqual(format_catalog_duration(6886), "1h 54m 46s")
        self.assertEqual(format_catalog_duration(920), "15m 20s")

    def test_visual_defaults_and_relative_embed(self) -> None:
        sig = inspect.signature(extract_keyframe)
        self.assertEqual(sig.parameters["resolution"].default, 1080)

        abs_frame = pathlib.Path("/home/user/youtube-research/micro-macro/analysis/livestreams/frames/MxyOhuzQsVY_001045.jpg")
        embed = format_markdown_embed(abs_frame, "00:10:45")
        self.assertEqual(
            embed,
            "![Visual Evidence: 00:10:45](frames/MxyOhuzQsVY_001045.jpg)\n*Timestamp: 00:10:45*",
        )
        self.assertNotIn("/home/", embed)


class TestHallucinationAndPromptEcho(unittest.TestCase):
    def test_punctuation_insensitive_repetition(self) -> None:
        self.assertTrue(is_hallucination_segment({"text": "Maksudnya, Maksudnya, Maksudnya,"}))
        self.assertTrue(is_hallucination_segment({"text": "Mucur, Mucur, Mucur, Mucur."}))
        self.assertTrue(is_hallucination_segment({"text": "ETH, ETH, ETH, ETH, BNB"}))
        self.assertTrue(is_hallucination_segment({"text": "Sampai jumpa di episode berikutnya."}))
        self.assertTrue(is_hallucination_segment({"text": "Bersambung..."}))

    def test_low_conf_cta_vs_real_speech(self) -> None:
        low_cta = {
            "text": "Jangan lupa subscribe, like, share, dan komen.",
            "no_speech_prob": 0.55,
            "avg_logprob": -0.9,
        }
        self.assertTrue(is_hallucination_segment(low_cta))

        real_speech = {
            "text": "Gimana guys porto kalian merah atau hijau, jangan lupa like share dan subscribe ya",
            "no_speech_prob": 0.05,
            "avg_logprob": -0.25,
        }
        self.assertFalse(is_hallucination_segment(real_speech))

    def test_prompt_echo_detection(self) -> None:
        terms = ["Mic", "Mac", "Liveshow", "BNB", "ETH", "FOMC", "Solana", "CPI", "public equity", "dividend yield"]
        seed = "Pembahasan market structure, public equity, valuation, cash flow, balance sheet, dividend yield."
        echo_seg = {
            "text": "Pembahasan market structure public equity price action dividend yield balance sheet BNB ETH FOMC Solana CPI",
            "no_speech_prob": 0.45,
            "avg_logprob": -0.85,
        }
        self.assertTrue(is_prompt_echo_segment(echo_seg, terms, style_seed=seed))

        normal_seg = {
            "text": "Menurut saya Bitcoin masih konsolidasi di atas 60 ribu sambil nunggu keputusan FOMC bulan depan.",
            "no_speech_prob": 0.04,
            "avg_logprob": -0.22,
        }
        self.assertFalse(is_prompt_echo_segment(normal_seg, terms, style_seed=seed))


class TestLockingAndScaffoldAndAudit(unittest.TestCase):
    def test_stale_lock_recovery_and_fresh_result_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = pathlib.Path(tmp)
            out_md = tpath / "abc12345678_Test.md"
            raw_json = tpath / "abc12345678_Test_raw.json"
            out_md.write_text("# Test\n", encoding="utf-8")
            raw_json.write_text(
                json.dumps({
                    "info": {"id": "abc12345678", "title": "Test", "duration": 120, "channel": "Ch", "language": "id"},
                    "pipeline": {"code_switch": {"active_presets": ["tech"], "glossary_terms_count": 5, "phonetic_corrections_count": 1}},
                    "segments": [{"start": 0.0, "end": 5.0, "text": "Halo dunia", "flags": []}],
                }),
                encoding="utf-8",
            )
            with mock.patch("whis_tube.audio.SCRATCH_DIR", tpath):
                locks_dir = tpath / "locks"
                locks_dir.mkdir()
                stale_lock = locks_dir / "abc12345678.lock"
                stale_lock.write_text(json.dumps({"pid": 99999999, "started_at": 1.0}), encoding="utf-8")
                lock_path, waited = _acquire_video_lock("abc12345678", wait_timeout_s=5.0)
                try:
                    self.assertFalse(waited)
                    self.assertTrue(lock_path.exists())
                finally:
                    lock_path.unlink(missing_ok=True)

            loaded = _load_fresh_completed_result(out_md, raw_json, {"id": "abc12345678"}, t0=0.0)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["total_segments"], 1)
            self.assertEqual(loaded["total_words"], 2)

    def _build_valid_workspace(self, root: pathlib.Path, vid: str = "MxyOhuzQsVY", duration_s: int = 1800) -> pathlib.Path:
        sc = scaffold_channel_workspace(
            workspace_root=str(root),
            channel_name="Micro Macro",
            channel_url="https://www.youtube.com/@MicMacLiveshow",
            video_id=vid,
            title="Test Episode 1",
            duration=str(duration_s),
            asset_type="videos",
            status="⏳ In Progress",
        )
        t_md = pathlib.Path(sc["recommended_transcript_path"])
        t_json = t_md.with_name(t_md.stem + "_raw.json")
        t_md.write_text("# Test Episode 1\n\n**[00:00:10 - 00:00:20]** Halo.\n", encoding="utf-8")
        t_json.write_text(
            json.dumps({"info": {"id": vid, "duration": duration_s}, "segments": []}),
            encoding="utf-8",
        )

        frames_dir = pathlib.Path(sc["recommended_frames_dir"])
        frame_names = [f"{vid}_00{i:02d}00.jpg" for i in range(1, 11)]
        for fn in frame_names:
            (frames_dir / fn).write_bytes(b"fake-jpg-bytes")

        body_blocks = []
        timestamps = [
            "00:01:00", "00:04:00", "00:08:00", "00:12:00", "00:16:00",
            "00:19:00", "00:22:00", "00:25:00", "00:27:00", "00:29:00",
        ]
        filler = " ".join(["Analisis mendalam percakapan pembicara angka metrik studi kasus dan verifikasi visual"] * 18)
        for idx, (fn, ts) in enumerate(zip(frame_names, timestamps), 1):
            body_blocks.append(
                f"### 4.{idx}. Segmen Pembahasan {idx} ({ts})\n\n"
                f"![Visual Evidence {idx}](frames/{fn})\n"
                f"*Timestamp: {ts}*\n\n"
                f"- **Pembicara:** {filler} dengan target 60.000 USD dan pertumbuhan 15%.\n"
            )

        report_text = (
            "# Analisis Video: Test Episode 1\n\n"
            "## 1. Video Metadata\n\n"
            f"- **Video ID:** `{vid}`\n"
            "- **Durasi:** 00:30:00\n"
            f"- **File Transkrip Mentah:** [raw-transcripts/videos/{t_md.name}](../../raw-transcripts/videos/{t_md.name})\n\n"
            "## 2. Executive Summary\n\nRingkasan lengkap dari 00:01:00 sampai 00:29:00.\n\n"
            "## 3. Visual Evidence & Key Screenshots\n\nTabel bukti visual 1920×1080.\n\n"
            "## 4. Deep Conceptual Deconstruction\n\n"
            + "\n".join(body_blocks)
            + "\n## 5. Technical Compliance Check\n\n- [x] Semua terpenuhi.\n"
        )
        rpath = pathlib.Path(sc["recommended_analysis_path"])
        rpath.write_text(report_text, encoding="utf-8")
        return rpath

    def test_scaffold_crlf_and_audit_pass_and_fail_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rpath = self._build_valid_workspace(root)

            # Verify CRLF on catalogs and idempotent status flip
            cat_video = root / "micro-macro" / "catalog_video.md"
            raw = cat_video.read_bytes()
            self.assertIn(b"\r\n", raw)
            self.assertEqual(raw.replace(b"\r\n", b"").count(b"\n"), 0)

            scaffold_channel_workspace(
                workspace_root=str(root),
                channel_name="Micro Macro",
                channel_url="https://www.youtube.com/@MicMacLiveshow",
                video_id="MxyOhuzQsVY",
                title="Test Episode 1",
                duration="1800",
                asset_type="videos",
                status="✅ **SELESAI**",
            )
            updated_cat = cat_video.read_text(encoding="utf-8")
            self.assertIn("1 Done, 0 Pending (#1 to #1)", updated_cat)
            self.assertIn("✅ **SELESAI**", updated_cat)

            with mock.patch("whis_tube.audit._probe_image_dimensions", return_value=(1920, 1080)):
                res = audit_research_report(str(rpath))
                self.assertTrue(res["passed"], format_audit_result(res))

                # 1. Fail on '$' LaTeX leak
                bad_text = rpath.read_text(encoding="utf-8") + "\nHarga $60,715 dan \\approx 5%.\n"
                rpath.write_text(bad_text, encoding="utf-8")
                res_latex = audit_research_report(str(rpath))
                self.assertFalse(res_latex["passed"])
                self.assertTrue(any("Anti-LaTeX" in e for e in res_latex["errors"]))

                # 2. Fail on orphan frame on disk
                orphan = rpath.parent / "frames" / "MxyOhuzQsVY_009999.jpg"
                orphan.write_bytes(b"orphan")
                res_orphan = audit_research_report(str(rpath))
                self.assertTrue(any("Orphan" in e for e in res_orphan["errors"]))
                orphan.unlink()

            # 3. Fail on 720p frames
            with mock.patch("whis_tube.audit._probe_image_dimensions", return_value=(1280, 720)):
                res_720 = audit_research_report(str(rpath))
                self.assertFalse(res_720["passed"])
                self.assertTrue(any("Sub-1080p" in e for e in res_720["errors"]))

            # 4. Fail on LF-corrupted catalog
            cat_video.write_bytes(cat_video.read_bytes().replace(b"\r\n", b"\n"))
            with mock.patch("whis_tube.audit._probe_image_dimensions", return_value=(1920, 1080)):
                res_lf = audit_research_report(str(rpath))
                self.assertTrue(any("CRLF violation" in e for e in res_lf["errors"]))

    def test_confined_path_and_linear_parsers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            valid = _resolve_confined_path(base, "MxyOhuzQsVY_Test.md")
            self.assertEqual(valid, (base / "MxyOhuzQsVY_Test.md").resolve())

            for bad in ("../evil.md", "../../etc/passwd", "/etc/passwd", "sub/file.md", "..\\evil.md", ".", "..", ""):
                with self.assertRaises(ValueError):
                    _resolve_confined_path(base, bad)

        catalog_sample = (
            "# Video Catalog: Test\r\n\r\n"
            "| No. | Video ID | Duration | Status | Title | Link |\r\n"
            "| :---: | :---: | :---: | :---: | :--- | :---: |\r\n"
            "| 1 | `MxyOhuzQsVY` | 1h 54m 46s | ✅ **SELESAI** | Mic Mac Ep 4 | [Watch](https://www.youtube.com/watch?v=MxyOhuzQsVY) |\r\n"
            "| invalid | `bad` | 1m | ⏳ | Not numeric | [Watch](https://example.com) |\r\n"
        )
        rows = _parse_catalog_rows(catalog_sample)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["video_id"], "MxyOhuzQsVY")
        self.assertEqual(rows[0]["num"], "1")

        full_headings = [
            "## 1. Video Metadata",
            "## 2. Executive Summary",
            "## 3. Visual Evidence & Key Screenshots",
            "## 4. Deep Conceptual Deconstruction",
            "## 5. Technical Compliance Check",
        ]
        self.assertEqual(_find_missing_sections(full_headings), [])
        self.assertEqual(
            _find_missing_sections(["## 1. Metadata", "### 4.1. Executive Summary Only"]),
            ["Executive Summary", "Visual Evidence", "Deep Conceptual Deconstruction", "Technical Compliance Check"],
        )


class TestCookiesJsRuntimeAndSidx(unittest.TestCase):
    def _sample_netscape_cookies(self, token: str = "FAKE_TEST_SESSION_TOKEN_DO_NOT_LEAK") -> str:
        return (
            "# Netscape HTTP Cookie File\n"
            f".youtube.com\tTRUE\t/\tTRUE\t1893456000\tSAPISID\t{token}\n"
            ".google.com\tTRUE\t/\tTRUE\t1893456000\tSID\tFAKE_SID_VALUE\n"
        )

    def test_detect_js_runtime_and_ytdlp_base_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = pathlib.Path(tmp)
            env_cookie = tpath / "env_cookies.txt"
            default_cookie = tpath / "default_cookies.txt"
            repo_cookie = tpath / "repo_cookies.txt"
            for p in (env_cookie, default_cookie, repo_cookie):
                p.write_text(self._sample_netscape_cookies(), encoding="utf-8")

            # Explicit JS runtime + YTDLP_COOKIES_FILE wins over browser & defaults
            with mock.patch.dict(
                os.environ,
                {
                    "YTDLP_JS_RUNTIMES": "node",
                    "YTDLP_COOKIES_FILE": str(env_cookie),
                    "YTDLP_COOKIES_FROM_BROWSER": "firefox",
                },
                clear=False,
            ):
                self.assertEqual(detect_js_runtime(), ("node", "env:YTDLP_JS_RUNTIMES"))
                cmd = get_ytdlp_base()
                self.assertIn("--js-runtimes", cmd)
                self.assertIn("node", cmd)
                self.assertIn("--cookies", cmd)
                self.assertIn(str(env_cookie), cmd)
                self.assertNotIn("--cookies-from-browser", cmd)

            # Browser fallback when YTDLP_COOKIES_FILE unset; JS runtime disabled via 'none'
            env_clear = {
                "YTDLP_JS_RUNTIMES": "none",
                "YTDLP_COOKIES_FILE": "",
                "YTDLP_COOKIES_FROM_BROWSER": "firefox",
            }
            with mock.patch.dict(os.environ, env_clear, clear=False):
                self.assertEqual(detect_js_runtime(), (None, "disabled"))
                cmd = get_ytdlp_base()
                self.assertNotIn("--js-runtimes", cmd)
                self.assertIn("--cookies-from-browser", cmd)
                self.assertIn("firefox", cmd)

            # Auto-detect node (deno absent) and default cookies path
            with (
                mock.patch.dict(
                    os.environ,
                    {"YTDLP_JS_RUNTIMES": "", "YTDLP_COOKIES_FILE": "", "YTDLP_COOKIES_FROM_BROWSER": ""},
                    clear=False,
                ),
                mock.patch("whis_tube.runtime.shutil.which", side_effect=lambda name: "/usr/bin/node" if name == "node" else None),
                mock.patch("whis_tube.runtime.get_default_cookies_path", return_value=default_cookie),
            ):
                self.assertEqual(detect_js_runtime(), ("node", "auto"))
                cmd = get_ytdlp_base()
                self.assertIn("--js-runtimes", cmd)
                self.assertIn("node", cmd)
                self.assertIn("--cookies", cmd)
                self.assertIn(str(default_cookie), cmd)

    def test_validate_inspect_and_import_cookies_never_leaks_tokens(self) -> None:
        secret = "ULTRA_SECRET_COOKIE_TOKEN_987654"
        with tempfile.TemporaryDirectory() as tmp:
            tpath = pathlib.Path(tmp)
            downloads = tpath / "Downloads"
            downloads.mkdir()
            target = tpath / "safe" / "cookies.txt"

            # Valid file in Downloads
            exported = downloads / "www.youtube.com_cookies.txt"
            exported.write_text(self._sample_netscape_cookies(secret), encoding="utf-8")
            ok, has_yt, size = validate_netscape_cookies_file(exported)
            self.assertTrue(ok)
            self.assertTrue(has_yt)
            self.assertGreater(size, 0)

            # Invalid robots.txt accidentally saved as cookies.txt must be rejected
            bad_robots = downloads / "bad_cookies.txt"
            bad_robots.write_text("User-agent: *\nDisallow: /api/\n", encoding="utf-8")
            ok_bad, has_yt_bad, _ = validate_netscape_cookies_file(bad_robots)
            self.assertFalse(ok_bad)
            self.assertFalse(has_yt_bad)
            with self.assertRaises(ValueError):
                import_cookies_file(source_path=str(bad_robots), move=False, target_path=target)

            # Inspect reports Downloads candidate without leaking secret token
            with (
                mock.patch.dict(
                    os.environ,
                    {"YTDLP_COOKIES_FILE": "", "YTDLP_COOKIES_FROM_BROWSER": ""},
                    clear=False,
                ),
                mock.patch("whis_tube.cookies.get_default_cookies_path", return_value=target),
                mock.patch("whis_tube.runtime.REPO_ROOT", tpath / "empty_repo"),
            ):
                status = inspect_youtube_cookies(downloads_dir=downloads)
                self.assertFalse(status["configured"])
                self.assertIn(str(exported), status["candidate_downloads"])
                self.assertNotIn(secret, json.dumps(status))

                # Auto-import from Downloads skips bad_cookies.txt and picks valid YouTube file
                res = import_cookies_file(source_path="", move=True, target_path=target, downloads_dir=downloads)
                self.assertEqual(res["status"], "imported")
                self.assertTrue(res["moved"])
                self.assertFalse(exported.exists())
                self.assertTrue(target.exists())
                self.assertNotIn(secret, json.dumps(res))

                status_after = inspect_youtube_cookies(downloads_dir=downloads)
                self.assertTrue(status_after["configured"])
                self.assertTrue(status_after["valid_format"])
                self.assertTrue(status_after["has_youtube_domain"])
                self.assertNotIn(secret, json.dumps(status_after))

    def test_auth_error_detection_and_guide(self) -> None:
        self.assertTrue(is_youtube_auth_error("ERROR: [youtube] abc: Sign in to confirm you're not a bot."))
        self.assertTrue(is_youtube_auth_error("WARNING: n challenge solving failed"))
        self.assertFalse(is_youtube_auth_error("HTTP Error 404: Not Found"))

        msg = format_ytdlp_error(
            RuntimeError("yt-dlp exited with code 1"),
            "ERROR: [youtube] abc: Sign in to confirm you're not a bot.",
        )
        self.assertIn("setup_youtube_cookies", msg)
        self.assertIn("bootstrap.py", msg)

        win_guide = format_youtube_cookies_guide("Windows")
        self.assertIn("App-Bound", win_guide)
        self.assertIn("robots.txt", win_guide)
        self.assertIn("NEVER", win_guide)

    def test_parse_sidx_segments_v0_and_v1(self) -> None:
        # Build synthetic sidx box v0 with 2 segments (timescale=1000, dur=5000 each)
        init_prefix = b"\x00\x00\x00\x18ftypmp42"
        sidx_pos = len(init_prefix)
        body_v0 = (
            struct.pack(">I", 0)         # version 0 + flags
            + struct.pack(">I", 1)       # reference_ID
            + struct.pack(">I", 1000)    # timescale
            + struct.pack(">II", 0, 16)  # earliest_pts=0, first_offset=16
            + struct.pack(">HH", 0, 2)   # reserved, ref_count=2
            + struct.pack(">III", 500, 5000, 0)
            + struct.pack(">III", 700, 5000, 0)
        )
        sidx_size_v0 = 8 + len(body_v0)
        blob_v0 = init_prefix + struct.pack(">I", sidx_size_v0) + b"sidx" + body_v0
        segs_v0 = _parse_sidx_segments(blob_v0, sidx_pos, sidx_size_v0)
        self.assertEqual(len(segs_v0), 2)
        base_byte = sidx_pos + sidx_size_v0 + 16
        self.assertEqual(segs_v0[0], (0.0, 5.0, base_byte, base_byte + 499))
        self.assertEqual(segs_v0[1], (5.0, 10.0, base_byte + 500, base_byte + 1199))

        # Build synthetic sidx box v1 (64-bit pts & offset)
        body_v1 = (
            struct.pack(">I", 1 << 24)    # version 1 + flags
            + struct.pack(">I", 1)        # reference_ID
            + struct.pack(">I", 1000)     # timescale
            + struct.pack(">QQ", 2000, 8) # earliest_pts=2000, first_offset=8
            + struct.pack(">HH", 0, 1)    # reserved, ref_count=1
            + struct.pack(">III", 1024, 4000, 0)
        )
        sidx_size_v1 = 8 + len(body_v1)
        blob_v1 = init_prefix + struct.pack(">I", sidx_size_v1) + b"sidx" + body_v1
        segs_v1 = _parse_sidx_segments(blob_v1, sidx_pos, sidx_size_v1)
        self.assertEqual(len(segs_v1), 1)
        base_v1 = sidx_pos + sidx_size_v1 + 8
        self.assertEqual(segs_v1[0], (2.0, 6.0, base_v1, base_v1 + 1023))

    def test_bootstrap_doctor_json_contains_onboarding_fields(self) -> None:
        bootstrap = REPO_ROOT / "bootstrap.py"
        if not bootstrap.is_file():
            self.skipTest("bootstrap.py not present")
        proc = subprocess.run(
            [sys.executable, str(bootstrap), "--doctor", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        payload = json.loads(proc.stdout)
        for key in (
            "deps_ready",
            "ready",
            "yt_dlp",
            "yt_dlp_ejs",
            "js_runtime",
            "cookies_configured",
            "cookies_mode",
            "cookies_default_target",
            "cookies_downloads_found",
            "next_steps",
        ):
            self.assertIn(key, payload)
        self.assertIsInstance(payload["next_steps"], list)


class TestSecurityHardeningAndBugFixes(unittest.TestCase):
    def test_url_and_ssrf_validators(self) -> None:
        self.assertEqual(
            validate_http_url("https://www.youtube.com/watch?v=F08iOg2I1do"),
            "https://www.youtube.com/watch?v=F08iOg2I1do",
        )
        for bad in (
            "",
            "file:///etc/passwd",
            "concat:/etc/passwd|/etc/hosts",
            "--exec=calc",
            "https://example.com/\r\nX-Injected: 1",
        ):
            with self.assertRaises(ValueError):
                validate_http_url(bad)

        for private_url in (
            "http://127.0.0.1/secret",
            "http://localhost:8080/",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
        ):
            with self.assertRaises(ValueError):
                validate_public_http_url(private_url)

    def test_env_cli_flag_injection_blocked(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "YTDLP_JS_RUNTIMES": "--exec evil",
                "YTDLP_COOKIES_FROM_BROWSER": "--exec evil",
                "YTDLP_COOKIES_FILE": "",
            },
            clear=False,
        ):
            self.assertEqual(detect_js_runtime(), (None, "invalid"))
            cmd = get_ytdlp_base()
            self.assertNotIn("--js-runtimes", cmd)
            self.assertNotIn("--cookies-from-browser", cmd)
            self.assertNotIn("--exec evil", cmd)

    def test_parse_ts_rejects_negative_components(self) -> None:
        self.assertEqual(parse_ts("01:02:03"), 3723.0)
        for bad_ts in ("01:-30:00", "-01:00", "00:00:-05", "01:60:00"):
            with self.assertRaises(ValueError):
                parse_ts(bad_ts)

    def test_is_pid_alive_cross_platform(self) -> None:
        self.assertTrue(_is_pid_alive(os.getpid()))
        self.assertFalse(_is_pid_alive(0))
        self.assertFalse(_is_pid_alive(-5))
        self.assertFalse(_is_pid_alive(99999999))

    def test_archive_extraction_blocks_symlinks_and_traversal(self) -> None:
        bootstrap_path = REPO_ROOT / "bootstrap.py"
        if not bootstrap_path.is_file():
            self.skipTest("bootstrap.py not present")
        spec = importlib.util.spec_from_file_location("whis_tube_bootstrap_test", bootstrap_path)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            tpath = pathlib.Path(tmp)
            dest = tpath / "out"
            dest.mkdir()

            # Tar symlink member rejected
            tar_sym = tpath / "sym.tar"
            with tarfile.open(tar_sym, "w") as tf:
                ti = tarfile.TarInfo("evil_link")
                ti.type = tarfile.SYMTYPE
                ti.linkname = "/etc/passwd"
                tf.addfile(ti)
            with self.assertRaises(RuntimeError):
                mod._safe_extract_tar(tar_sym, dest)

            # Tar traversal member rejected
            tar_trav = tpath / "trav.tar"
            with tarfile.open(tar_trav, "w") as tf:
                payload = b"bad"
                ti = tarfile.TarInfo("../escape.txt")
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
            with self.assertRaises(RuntimeError):
                mod._safe_extract_tar(tar_trav, dest)

            # Zip symlink entry rejected
            zip_sym = tpath / "sym.zip"
            with zipfile.ZipFile(zip_sym, "w") as zf:
                zi = zipfile.ZipInfo("evil_link")
                zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(zi, "/etc/passwd")
            with self.assertRaises(RuntimeError):
                mod._safe_extract_zip(zip_sym, dest)

            # Zip traversal entry rejected
            zip_trav = tpath / "trav.zip"
            with zipfile.ZipFile(zip_trav, "w") as zf:
                zf.writestr("../escape.txt", "bad")
            with self.assertRaises(RuntimeError):
                mod._safe_extract_zip(zip_trav, dest)

    def test_audit_path_traversal_and_duration_label(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = pathlib.Path(tmp) / "chan"
            report_dir = ws / "analysis" / "livestreams"
            report_dir.mkdir(parents=True)
            (report_dir / "frames").mkdir()
            report_path = report_dir / "chan_live_1_abcdefghijk_Test.md"

            bad_report = (
                "![escape](frames/../../outside.jpg)\n"
                "[raw](../../raw-transcripts/livestreams/../../../../etc/passwd.md)\n"
            )
            errs, _warns, _stats = _check_frames(report_path, bad_report, "abcdefghijk", 1, True)
            self.assertTrue(any("traversal" in e.lower() or "escapes" in e.lower() for e in errs))

            t_md, t_json = _resolve_transcript_paths(report_path, bad_report, "")
            self.assertIsNone(t_md)
            self.assertIsNone(t_json)

            dur = _detect_duration_seconds("- **Durasi Total:** `01:32:54` (5.574s)", None)
            self.assertEqual(dur, 5574)

    def test_bootstrap_runs_stdlib_only_isolated(self) -> None:
        bootstrap = REPO_ROOT / "bootstrap.py"
        if not bootstrap.is_file():
            self.skipTest("bootstrap.py not present")
        proc = subprocess.run(
            [sys.executable, "-I", str(bootstrap), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--import-cookies", proc.stdout)

    def test_ssrf_cgnat_6to4_teredo_and_https_only(self) -> None:
        for blocked in (
            "http://100.64.0.1/",
            "http://100.100.100.200/latest/meta-data/",
            "http://[2002:7f00:0001::]/",
            "http://[2001:0:4136:e378:8000:63bf:3fff:fdd2]/",
            "http://[64:ff9b::127.0.0.1]/",
            "http://[::127.0.0.1]/",
        ):
            with self.assertRaises(ValueError):
                validate_public_http_url(blocked)

        with self.assertRaises(ValueError):
            validate_public_http_url("http://8.8.8.8/", https_only=True)
        self.assertEqual(validate_public_http_url("https://8.8.8.8/", https_only=True), "https://8.8.8.8/")

    def test_cookie_domain_spoofing_and_header_only_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = pathlib.Path(tmp)
            for idx, content in enumerate(
                (
                    "# Netscape HTTP Cookie File\n",
                    "# Netscape HTTP Cookie File\nevil-youtube.com\tTRUE\t/\tTRUE\t1893456000\tSAPISID\tFAKE\n",
                    "# Netscape HTTP Cookie File\nyoutube.com.attacker.org\tTRUE\t/\tTRUE\t1893456000\tSAPISID\tFAKE\n",
                )
            ):
                p = tpath / f"spoof_{idx}.txt"
                p.write_text(content, encoding="utf-8")
                ok, has_yt, _ = validate_netscape_cookies_file(p)
                if idx == 0:
                    self.assertFalse(ok)
                    self.assertFalse(has_yt)
                else:
                    self.assertTrue(ok)
                    self.assertFalse(has_yt)

            good = tpath / "good.txt"
            good.write_text(
                "# Netscape HTTP Cookie File\n"
                ".youtube.com\tTRUE\t/\tTRUE\t1893456000\tSAPISID\tFAKE\n",
                encoding="utf-8",
            )
            self.assertEqual(validate_netscape_cookies_file(good)[:2], (True, True))

    def test_list_channel_videos_non_positive_limit(self) -> None:
        with mock.patch("whis_tube.utils.run_command") as run_mock:
            self.assertEqual(list_channel_videos("https://www.youtube.com/@test", limit=0), [])
            self.assertEqual(list_channel_videos("https://www.youtube.com/@test", limit=-5), [])
            run_mock.assert_not_called()

    def test_scaffold_sanitizes_catalog_markdown_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            scaffold_channel_workspace(
                workspace_root=str(root),
                channel_name="Chan | Evil\n# H1",
                channel_url="https://www.youtube.com/@test",
                video_id="abc`123|x\ny",
                title="Bad | Title\nInjected",
                duration="120",
                asset_type="videos",
                status="⏳ In\nProgress | X",
            )
            cat_file = root / "chan-evil-h1" / "catalog_video.md"
            raw = cat_file.read_bytes()
            self.assertEqual(raw.replace(b"\r\n", b"").count(b"\n"), 0)
            rows = _parse_catalog_rows(cat_file.read_text(encoding="utf-8"))
            self.assertEqual(len(rows), 1)
            self.assertNotIn("`", rows[0]["video_id"])
            self.assertNotIn("\n", rows[0]["title"])
            self.assertNotIn("|", rows[0]["title"])
            self.assertNotIn("\n", rows[0]["status"])

    def test_keypool_mark_dead_clears_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = pathlib.Path(tmp) / "state.json"
            pool = KeyPool(["gsk_" + "a" * 32, "gsk_" + "b" * 32], state_path=state_path)
            pool.cooldown(0, 300, "RPM")
            self.assertIn(0, pool.cool)
            pool.mark_dead(0)
            self.assertIn(0, pool.dead)
            self.assertNotIn(0, pool.cool)
            self.assertEqual(pool.live(), 1)

    def test_bootstrap_https_download_and_extract_size_caps(self) -> None:
        bootstrap_path = REPO_ROOT / "bootstrap.py"
        if not bootstrap_path.is_file():
            self.skipTest("bootstrap.py not present")
        spec = importlib.util.spec_from_file_location("whis_tube_bootstrap_caps", bootstrap_path)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            tpath = pathlib.Path(tmp)
            dest = tpath / "out"
            dest.mkdir()
            with self.assertRaises(ValueError):
                mod._download_file("http://8.8.8.8/file.zip", tpath / "f.zip", quiet=True)
            with self.assertRaises(ValueError):
                mod._download_file("https://127.0.0.1/file.zip", tpath / "f.zip", quiet=True)

            payload = b"A" * 128
            big_tar = tpath / "big.tar"
            with tarfile.open(big_tar, "w") as tf:
                ti = tarfile.TarInfo("big.bin")
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))

            big_zip = tpath / "big.zip"
            with zipfile.ZipFile(big_zip, "w") as zf:
                zf.writestr("big.bin", payload)

            with mock.patch.object(mod, "MAX_EXTRACT_BYTES", 64):
                with self.assertRaises(RuntimeError):
                    mod._safe_extract_tar(big_tar, dest)
                with self.assertRaises(RuntimeError):
                    mod._safe_extract_zip(big_zip, dest)

    def test_visual_symlink_guard_and_remote_protocol_whitelist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = pathlib.Path(tmp) / "frame.jpg"
            with (
                mock.patch("whis_tube.visual.ensure_runtime_binaries"),
                mock.patch("whis_tube.visual.get_ytdlp_base", return_value=["yt-dlp"]),
                mock.patch("whis_tube.visual.validate_public_http_url", side_effect=lambda u: u),
                mock.patch("whis_tube.visual.run_command") as run_mock,
            ):
                run_mock.side_effect = [
                    subprocess.CompletedProcess(["yt-dlp"], 0, "https://cdn.example.com/live.m3u8\n", ""),
                    subprocess.CompletedProcess(["yt-dlp"], 0, "abcdefghijk\n", ""),
                ]
                with mock.patch.object(pathlib.Path, "is_symlink", return_value=True):
                    with self.assertRaises(ValueError):
                        extract_keyframe("https://www.youtube.com/watch?v=abcdefghijk", "00:01:00", output_path=str(out_file))

            # Verify -protocol_whitelist is passed to remote ffmpeg stream extraction
            captured_cmds = []

            def fake_run(cmd, check=True, timeout=None):
                captured_cmds.append(cmd)
                if cmd[0] == "yt-dlp" and "-g" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "https://cdn.example.com/live.m3u8\n", "")
                if cmd[0] == "yt-dlp" and "--get-id" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "abcdefghijk\n", "")
                if cmd[0] == "ffmpeg":
                    out_file.write_bytes(b"jpg")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[0] == "ffprobe":
                    return subprocess.CompletedProcess(cmd, 0, "1920x1080\n", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                mock.patch("whis_tube.visual.ensure_runtime_binaries"),
                mock.patch("whis_tube.visual.get_ytdlp_base", return_value=["yt-dlp"]),
                mock.patch("whis_tube.visual.validate_public_http_url", side_effect=lambda u: u),
                mock.patch("whis_tube.visual.run_command", side_effect=fake_run),
            ):
                extract_keyframe("https://www.youtube.com/watch?v=abcdefghijk", "00:01:00", output_path=str(out_file))

            ffmpeg_cmds = [c for c in captured_cmds if c and c[0] == "ffmpeg"]
            self.assertGreaterEqual(len(ffmpeg_cmds), 1)
            self.assertIn("-protocol_whitelist", ffmpeg_cmds[0])
            idx = ffmpeg_cmds[0].index("-protocol_whitelist")
            self.assertEqual(ffmpeg_cmds[0][idx + 1], "https,http,tls,tcp,crypto")

    def test_download_audio_rejects_malicious_format_id(self) -> None:
        info = {
            "id": "abcdefghijk",
            "formats": [
                {
                    "format_id": "--exec=evil",
                    "vcodec": "none",
                    "acodec": "opus",
                    "protocol": "https",
                    "abr": 160,
                }
            ],
        }
        seen_cmds = []

        def fake_run(cmd, check=True, timeout=None):
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, "", "failed")

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch("whis_tube.audio.SCRATCH_DIR", pathlib.Path(tmp)),
                mock.patch("whis_tube.audio.get_ytdlp_base", return_value=["yt-dlp"]),
                mock.patch("whis_tube.audio.run_command", side_effect=fake_run),
            ):
                with self.assertRaises(RuntimeError):
                    download_audio("https://www.youtube.com/watch?v=abcdefghijk", info)

        self.assertTrue(all("--exec=evil" not in c for c in seen_cmds))


if __name__ == "__main__":
    unittest.main()
