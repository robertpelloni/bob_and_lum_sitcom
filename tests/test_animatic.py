#!/usr/bin/env python3
"""Tests for production/animatic.py (IDEAS #5 — animatic before pixels).

Conventions (repo, MEMORY): patch through `func.__globals__` — `runpy.run_path`
returns a COPY of the namespace and silently no-ops dict patches. Extract-and-
test-in-the-same-turn: these pins landed with the tool, not after a live run.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "production"))

import animatic  # noqa: E402


class ShotlistTests(unittest.TestCase):
    def test_load_shotlist_includes_title_card(self):
        rows = animatic.load_shotlist("S1E1")
        self.assertTrue(rows)
        self.assertEqual(rows[0]["clip_id"], "E1-00")
        self.assertTrue(animatic.is_title(rows[0]))
        self.assertFalse(animatic.is_title(rows[1]))

    def test_load_shotlist_missing_file_names_path(self):
        with self.assertRaises(ValueError) as ctx:
            animatic.load_shotlist("NOPE")
        self.assertIn("shotlist unreadable", str(ctx.exception))

    def test_garbage_duration_falls_back(self):
        # pin the same fallback tts_pass uses — a malformed duration_s must not
        # abort the whole animatic
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ep = root / "S1E1"
            ep.mkdir()
            (ep / "shotlist.csv").write_text(
                "clip_id,kind,dialogue,duration_s\n"
                "E1-00,title card,,4.0\n"
                "E1-01,visual,,not-a-number\n",
                encoding="utf-8")
            rows = animatic.load_shotlist("S1E1", root=root)
        self.assertEqual(rows[1]["duration_s"], 10.0)


class PickStillTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.ep = self.root / "S1E1"
        (self.ep / "clips").mkdir(parents=True)
        self.refs = self.root / "refs"
        self.refs.mkdir()

    def tearDown(self):
        self.td.cleanup()

    def test_clip_frame_wins_when_present(self):
        (self.ep / "clips" / "E1-02.mp4").write_bytes(b"x")
        row = {"clip_id": "E1-02", "kind": "dialogue"}
        got = animatic.pick_still(row, self.ep, self.refs, 0)
        self.assertEqual(got["source"], "clip-frame")
        self.assertFalse(got["pending"])
        self.assertTrue(got["needs_frame_extract"])

    def test_missing_clip_uses_ref_and_marks_pending(self):
        (self.refs / "actual-duo.jpg").write_bytes(b"x")
        row = {"clip_id": "E1-11", "kind": "dialogue"}
        got = animatic.pick_still(row, self.ep, self.refs, 0)
        self.assertEqual(got["source"], "ref:actual-duo.jpg")
        self.assertTrue(got["pending"])
        self.assertFalse(got["needs_frame_extract"])

    def test_refs_cycle_by_index(self):
        for name in ("actual-duo.jpg", "actual-bob-portrait.jpg"):
            (self.refs / name).write_bytes(b"x")
        row = {"clip_id": "E1-11", "kind": "dialogue"}
        a = animatic.pick_still(row, self.ep, self.refs, 0)
        b = animatic.pick_still(row, self.ep, self.refs, 1)
        self.assertNotEqual(a["source"], b["source"])

    def test_no_refs_falls_back_to_slate(self):
        row = {"clip_id": "E1-11", "kind": "dialogue"}
        got = animatic.pick_still(row, self.ep, self.refs, 0)
        self.assertEqual(got["source"], "slate")
        self.assertIsNone(got["path"])
        self.assertTrue(got["pending"])

    def test_title_card_uses_title_file(self):
        (self.ep / "title-card.mp4").write_bytes(b"x")
        row = {"clip_id": "E1-00", "kind": "title card"}
        got = animatic.pick_still(row, self.ep, self.refs, 0)
        self.assertEqual(got["source"], "title-card-frame")
        self.assertFalse(got["pending"])


class DurationTests(unittest.TestCase):
    def test_audio_extends_past_shotlist(self):
        # 10s shotlist, 12s speech -> 12 + TAIL_PAD
        d = animatic.segment_duration(12.0, 10.0)
        self.assertAlmostEqual(d, 12.0 + animatic.TAIL_PAD_S)

    def test_shotlist_wins_when_longer(self):
        d = animatic.segment_duration(3.0, 10.0)
        self.assertAlmostEqual(d, 10.0)

    def test_none_audio_uses_shotlist(self):
        d = animatic.segment_duration(None, 8.0)
        self.assertAlmostEqual(d, 8.0)

    def test_clamped_to_band(self):
        self.assertEqual(animatic.segment_duration(None, 0.2), animatic.MIN_SEG_S)
        self.assertEqual(animatic.segment_duration(100.0, 10.0), animatic.MAX_SEG_S)


class CommandTests(unittest.TestCase):
    def test_kenburns_with_audio_maps_both_streams(self):
        cmd = animatic.kenburns_cmd(Path("ffmpeg"), Path("s.jpg"),
                                    Path("a.wav"), Path("o.mp4"), 5.0)
        joined = " ".join(cmd)
        self.assertIn("-loop 1", joined)
        self.assertIn("zoompan", joined)
        self.assertIn("libx264", joined)
        self.assertIn("[1:a]", joined)
        self.assertIn("o.mp4", joined)

    def test_kenburns_without_audio_still_gets_silent_track(self):
        # every segment carries stereo audio so concat can share one graph
        cmd = animatic.kenburns_cmd(Path("ffmpeg"), Path("s.jpg"),
                                    None, Path("o.mp4"), 5.0)
        joined = " ".join(cmd)
        self.assertIn("anullsrc", joined)
        self.assertIn("[1:a]", joined)
        self.assertIn("aac", joined)
        self.assertIn("zoompan", joined)

    def test_concat_normalizes_fps_and_size(self):
        cmd = animatic.concat_cmd(Path("ffmpeg"),
                                  [Path("a.mp4"), Path("b.mp4")], Path("o.mp4"))
        joined = " ".join(cmd)
        self.assertIn("concat=n=2", joined)
        self.assertIn(f"fps={animatic.TARGET_FPS}", joined)
        self.assertIn(f"scale={animatic.TARGET_W}:{animatic.TARGET_H}", joined)
        self.assertIn("[outa]", joined)

    def test_label_still_escapes_colon(self):
        cmd = animatic.label_still_cmd(Path("ffmpeg"), Path("s.jpg"),
                                       Path("o.jpg"), "E1-11", "PENDING: generation")
        joined = " ".join(cmd)
        self.assertIn("drawtext", joined)
        self.assertIn("E1-11", joined)
        self.assertIn(r"PENDING\: generation", joined)


class PlanTests(unittest.TestCase):
    def test_plan_marks_missing_clips_pending(self):
        plan = animatic.plan_segments(
            [{"clip_id": "E1-00", "kind": "title card", "dialogue": "", "duration_s": 4.0},
             {"clip_id": "E1-01", "kind": "visual", "dialogue": "", "duration_s": 10.0},
             {"clip_id": "E1-11", "kind": "dialogue", "dialogue": "BOB: hi", "duration_s": 10.0}],
            ep_dir=Path("/nope/ep"), refs_dir=Path("/nope/refs"),
            audio_dir=Path("/nope/audio"))
        self.assertFalse(plan[0]["pending"])   # title is never "pending generation"
        self.assertTrue(plan[2]["pending"])
        self.assertIsNone(plan[2]["audio"])    # no staged track at /nope

    def test_summarize_rows_have_contract_keys(self):
        plan = [{"clip_id": "E1-01", "pending": False, "still_source": "clip-frame",
                 "audio_source": "staged-tts", "duration_s": 10.0, "shotlist_s": 10.0,
                 "build": "ok"}]
        rows = animatic._summarize(plan, planned=False)
        self.assertEqual(rows[0]["clip_id"], "E1-01")
        self.assertEqual(rows[0]["build"], "ok")
        self.assertIn("pending", rows[0])


class ReportTests(unittest.TestCase):
    def test_format_report_includes_table_and_error(self):
        report = {"episode": "S1E1", "mode": "build", "output": None,
                  "error": "concat failed", "rows":
                      [{"clip_id": "E1-01", "pending": True, "still": "slate",
                        "audio": "silence", "duration_s": 10.0, "shotlist_s": 10.0,
                        "build": "FAIL"}]}
        text = animatic.format_report(report)
        self.assertIn("ERROR: concat failed", text)
        self.assertIn("| E1-01 | YES |", text)


class CheckModeTests(unittest.TestCase):
    def test_check_mode_needs_no_ffmpeg(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ep = root / "S1E1"
            ep.mkdir()
            (ep / "shotlist.csv").write_text(
                "clip_id,kind,dialogue,duration_s\n"
                "E1-00,title card,,4.0\n"
                "E1-01,visual,,10.0\n",
                encoding="utf-8")
            report = animatic.build_animatic("S1E1", root=root, check_only=True)
        self.assertEqual(report["mode"], "check")
        self.assertIsNone(report["output"])
        self.assertEqual(len(report["segments"]), 2)


if __name__ == "__main__":
    unittest.main()
