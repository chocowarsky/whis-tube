import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from whis_tube import research, server


class ResearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test_raw.json"
        self.raw = {
            "info": {"id": "Ab_cD-01234", "title": "Wawancara"},
            "segments": [
                {"start": 0, "end": 2, "text": "Karier orang lain"},
                {"start": 3, "end": 4, "text": "Halo, RANI"},
                {"start": 4, "end": 7, "text": "Putri! Bagaimana karier kamu?"},
                {"start": 7.5, "end": 10, "text": "Aku mulai di sini.", "flags": ["uncertain"]},
                {"start": 11, "end": 14, "text": "Raniyah"},
                {"start": 20, "end": 23, "text": "Saya pindah kota.", "speaker": "S2"},
            ],
        }
        self.path.write_text(json.dumps(self.raw), encoding="utf-8")

    def select(self, **kwargs):
        return research.extract_relevant_segments(str(self.path), "Rani Putri", **kwargs)

    def test_split_name_dedup_and_context(self):
        original = self.path.read_bytes()
        result = self.select(objectives=["karier"], context=1)
        self.assertEqual(result["anchor_count"], 2)
        rows = result["segments"]
        self.assertEqual([r["index"] for r in rows], [0, 1, 2, 3])
        self.assertTrue(rows[0]["context_only"])
        self.assertEqual(rows[2]["objective_matches"], ["karier"])
        self.assertEqual(rows[3]["flags"], ["uncertain"])
        self.assertIsNone(rows[3]["speaker"])
        self.assertTrue(rows[3]["url"].endswith("&t=7s"))
        self.assertEqual(self.path.read_bytes(), original)

    def test_reviewed_range_without_name(self):
        result = self.select(context=0, include_ranges=["00:20-00:22"], aliases=["Rani"])
        self.assertEqual([r["index"] for r in result["segments"]], [1, 2, 5])
        self.assertEqual(result["segments"][-1]["speaker"], "S2")
        self.assertTrue(result["segments"][-1]["in_requested_range"])

    def test_no_match_even_when_topic_matches(self):
        data = asyncio.run(server.extract_relevant_segments(str(self.path), "Ayu", objectives=["karier"]))
        self.assertEqual(json.loads(data)["status"], "no_match")
        self.assertEqual(json.loads(data)["segments"], [])

    def test_invalid_inputs(self):
        for kwargs in ({"context": -1}, {"include_ranges": ["9-1"]}, {"aliases": ["  "]}):
            with self.assertRaises(ValueError):
                self.select(**kwargs)
        for invalid in ("", "   ", "..."):
            with self.assertRaises(ValueError):
                research.extract_relevant_segments(str(self.path), invalid)
        self.raw["segments"][2]["start"] = -1
        self.path.write_text(json.dumps(self.raw), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.select()

    @patch("whis_tube.research.get_ytdlp_base", return_value=["yt-dlp"])
    @patch("whis_tube.research.subprocess.run")
    def test_search(self, run, base):
        entry = {"id": "Ab_cD-01234", "url": "https://example.org", "duration": 12}
        entries = [None, {"id": "../bad"}, entry, entry]
        run.return_value = subprocess.CompletedProcess([], 0, json.dumps({"entries": entries}))
        result = json.loads(asyncio.run(server.search_youtube("--example", 4)))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["url"], "https://www.youtube.com/watch?v=Ab_cD-01234")
        self.assertEqual(run.call_args.args[0][-2:], ["--", "ytsearch4:--example"])
        for query, limit in [(" ", 10), ("x", 0), ("x", 101)]:
            with self.assertRaises(ValueError):
                research.search_youtube(query, limit)
        run.return_value = subprocess.CompletedProcess([], 1, "", "sensitive text")
        with self.assertRaises(RuntimeError) as error:
            research.search_youtube("test")
        self.assertNotIn("sensitive text", str(error.exception))

    def test_cli(self):
        cmd = [sys.executable, "-m", "whis_tube", "--extract-relevant", str(self.path)]
        proc = subprocess.run(cmd + ["--focus", "Rani", "--context", "0"], capture_output=True, check=True)
        self.assertEqual(json.loads(proc.stdout)["anchor_count"], 1)
        self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
