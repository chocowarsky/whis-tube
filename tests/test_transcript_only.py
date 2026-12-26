import asyncio
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from yt_dlp import YoutubeDL
from whis_tube import audio, server


URL = "https://www.youtube.com/watch?v=Ab_cD-01234"


class TranscriptOnlyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enter_patch("SCRATCH_DIR", self.root)
        self.enter_patch("CKPT_ROOT", self.root)
        self.enter_patch("get_ytdlp_base", lambda: ["yt-dlp"])

    def enter_patch(self, name, value):
        item = patch.object(audio, name, value)
        item.start()
        self.addCleanup(item.stop)

    def test_only_audio_selectors_even_on_failure(self):
        formats = [{"format_id": "18", "vcodec": "avc1", "acodec": "aac", "protocol": "https"},
                   {"format_id": "251", "vcodec": "none", "acodec": "opus", "protocol": "https"}]
        info = {"id": "Ab_cD-01234", "formats": formats}
        with patch.object(audio, "run_command", return_value=subprocess.CompletedProcess([], 1)) as run:
            with self.assertRaisesRegex(RuntimeError, "Video fallback disabled"):
                audio.download_audio(URL, info, transcript_only=True)
            commands = [call.args[0] for call in run.call_args_list]
            self.assertEqual(len(commands), 3)
            with YoutubeDL({"quiet": True, "ignoreconfig": True}) as ydl:
                for cmd in commands:
                    self.assertIn("--ignore-config", cmd)
                    self.assertIn("--no-write-thumbnail", cmd)
                    choose = ydl.build_format_selector(cmd[cmd.index("-f") + 1])
                    for tracks in (formats, formats[:1]):
                        selected = list(choose({"formats": tracks, "incomplete_formats": False,
                                                "has_merged_format": True}))
                        self.assertEqual(selected, tracks[1:])
            run.reset_mock()
            with self.assertRaises(RuntimeError):
                audio.download_audio(URL, info)
            self.assertIn("ba/18/b", run.call_args.args[0])

    def test_transcribe_text_artifacts_without_visual_tools(self):
        def command(cmd, **kwargs):
            if cmd[0] == "ffprobe":
                data = {"streams": [{"codec_name": "opus", "sample_rate": "48000"}]}
            else:
                self.assertIn("--ignore-config", cmd)
                self.assertIn("--no-write-thumbnail", cmd)
                if "--dump-json" in cmd:
                    self.assertIn("--skip-download", cmd)
                else:
                    self.assertEqual(cmd[cmd.index("-f") + 1], "bestaudio")
                    Path(cmd[cmd.index("-o") + 1].replace("%(ext)s", "webm")).write_bytes(b"audio")
                data = {"id": "Ab_cD-01234", "title": "Interview", "duration": 10}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(data))

        segment = {"start": 1, "end": 3, "text": "Saya bekerja di sini.", "flags": ["uncertain"]}
        self.enter_patch("run_command", command)
        self.enter_patch("ensure_runtime_binaries", lambda: None)
        self.enter_patch("load_groq_keys", lambda: ["placeholder"])
        self.enter_patch("to_flac16k", lambda src: src)
        self.enter_patch("ffprobe_duration", lambda src: 10)
        self.enter_patch("load_or_make_plan", lambda *args: ([(0, 10, "end")], False))
        self.enter_patch("load_chunk_ckpt", lambda *args: ([segment], []))
        self.enter_patch("prune_scratch_cache", lambda: None)
        md = self.root / "text.md"
        with patch.object(server, "_extract_keyframe") as visual:
            result = asyncio.run(server.transcribe_youtube(URL, str(md), transcript_only=True))
            self.assertIn("Transcription Successful", result)
            visual.assert_not_called()
        raw = json.loads((self.root / "text_raw.json").read_text(encoding="utf-8"))
        self.assertTrue(raw["pipeline"]["transcript_only"])
        self.assertEqual(raw["segments"], [segment])
        self.assertNotIn("frame", md.read_text(encoding="utf-8").lower())
        self.assertFalse(list(self.root.glob("*.jpg")))

    def test_cli_mode(self):
        args = server._build_cli_parser().parse_args(["--transcribe", URL, "--transcript-only"])
        self.assertTrue(args.transcript_only)
        with patch("sys.argv", ["whis-tube", "--transcript-only", "--keyframe", URL, "0"]), \
                patch("sys.stderr"), self.assertRaises(SystemExit) as exit_code:
            server.main()
        self.assertEqual(exit_code.exception.code, 2)
