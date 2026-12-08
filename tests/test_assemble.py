"""Tests for production/assemble.py planning and QC math.

These run without ffmpeg: subprocess and ffprobe are stubbed so the duration/
verdict logic is exercised deterministically. The real encode path is proven
by running the tool itself (QC: PASS (partial) recorded in CHANGELOG 1.8.1).
"""
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "production"))
import assemble  # noqa: E402


class PlanTests(unittest.TestCase):
    def test_shotlist_is_the_plan(self):
        """The CSV is the source of truth: 19 segments, title first, clips ordered."""
        ep_dir, plan = assemble.load_plan("S1E1")
        self.assertEqual(len(plan), 19)
        self.assertEqual(plan[0]["id"], "E1-00")
        self.assertEqual(plan[0]["src"], ep_dir / "title-card.mp4")
        self.assertEqual(plan[-1]["id"], "E1-18")
        self.assertEqual(plan[-1]["src"], ep_dir / "clips" / "E1-18.mp4")
        self.assertEqual(plan[1]["expected_s"], 10)

    def test_missing_episode_raises(self):
        with self.assertRaises(SystemExit):
            # nonexistent episode -> read_text fails on the shotlist path
            assemble.load_plan("S9E9")


class QcMathTests(unittest.TestCase):
    def test_total_vs_measured_sum(self):
        """QC compares output duration to MEASURED input sums, not nominal specs."""
        items = [{"id": "a", "expected_s": 10.0, "actual_s": 10.027},
                 {"id": "b", "expected_s": 10.0, "actual_s": 10.027}]
        fake_exe = pathlib.Path("fake-ffmpeg")
        with mock.patch.object(assemble, "ffprobe", return_value=(20.054, 1280, 720, True)), \
             mock.patch.object(assemble, "FFMPEG", fake_exe), \
             mock.patch.object(assemble.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stderr="")
            _, problems = assemble.check_output(pathlib.Path("out.mp4"), items)
        self.assertEqual(problems, [])

    def test_duration_drift_is_flagged(self):
        """A concat whose total drifts past tolerance from the measured sum fails."""
        items = [{"id": "a", "expected_s": 10.0, "actual_s": 10.027},
                 {"id": "b", "expected_s": 10.0, "actual_s": 10.027}]
        with mock.patch.object(assemble, "ffprobe", return_value=(25.0, 1280, 720, True)), \
             mock.patch.object(assemble, "FFMPEG", pathlib.Path("fake-ffmpeg")), \
             mock.patch.object(assemble.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stderr="")
            _, problems = assemble.check_output(pathlib.Path("out.mp4"), items)
        self.assertTrue(any("sum of measured parts" in p for p in problems))

    def test_decode_errors_are_flagged(self):
        items = [{"id": "a", "expected_s": 10.0, "actual_s": 10.0}]
        with mock.patch.object(assemble, "ffprobe", return_value=(10.0, 1280, 720, True)), \
             mock.patch.object(assemble, "FFMPEG", pathlib.Path("fake-ffmpeg")), \
             mock.patch.object(assemble.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=1, stderr="corrupt frame")
            _, problems = assemble.check_output(pathlib.Path("out.mp4"), items)
        self.assertTrue(any("decode errors" in p for p in problems))


if __name__ == "__main__":
    unittest.main()
