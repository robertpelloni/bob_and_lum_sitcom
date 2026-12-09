"""Contract tests for production/qc_review.py (v1.8.19).

Cover the honesty contract: integrity verdicts must FAIL on every form of bad
media that burned us (zero-byte download, no video stream, unplayable
container, out-of-band duration) and WARN where the downstream gate would fail
for a different reason (no audio). The runner is faked at the subprocess
boundary so classification is fast and deterministic; the real
ffmpeg/PIL path is exercised by the live S1E1 run, not here.
"""
import json
import runpy
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
QR = runpy.run_path(str(REPO / "production" / "qc_review.py"))


def fake_runner(probe_json=None, rc=0):
    """Stand-in for run_tool: returns canned ffprobe output."""
    def _run(cmd, timeout=120):
        return rc, (probe_json if probe_json is not None else "{}"), ""
    return _run


def probe_json_with(video=True, audio=True, dur="10.0"):
    streams = []
    if video:
        streams.append({"codec_type": "video"})
    if audio:
        streams.append({"codec_type": "audio"})
    return json.dumps({"streams": streams, "format": {"duration": dur}})


class ProbeClipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="qcr_test_")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _clip(self, name="E1-01.mp4", size=1234):
        p = self.dir / name
        p.write_bytes(b"x" * size)
        return p

    def test_healthy_clip_is_ok(self):
        row = QR["probe_clip"](self._clip(), fake_runner(probe_json_with()))
        self.assertEqual(row["verdict"], "OK")
        self.assertEqual(row["duration"], 10.0)

    def test_missing_file_fails(self):
        row = QR["probe_clip"](self.dir / "nope.mp4", fake_runner(probe_json_with()))
        self.assertEqual(row["verdict"], "FAIL")
        self.assertIn("missing", row["reason"])

    def test_zero_byte_fails_with_the_download_lesson(self):
        row = QR["probe_clip"](self._clip(size=0), fake_runner(probe_json_with()))
        self.assertEqual(row["verdict"], "FAIL")
        self.assertIn("zero-byte", row["reason"])

    def test_ffprobe_nonzero_rc_fails(self):
        row = QR["probe_clip"](self._clip(), fake_runner(rc=3))
        self.assertEqual(row["verdict"], "FAIL")
        self.assertIn("ffprobe failed", row["reason"])

    def test_non_json_output_fails_as_corrupt_container(self):
        row = QR["probe_clip"](self._clip(), fake_runner(probe_json="garbage", rc=0))
        self.assertEqual(row["verdict"], "FAIL")
        self.assertIn("non-JSON", row["reason"])

    def test_no_video_stream_fails(self):
        row = QR["probe_clip"](self._clip(),
                               fake_runner(probe_json_with(video=False)))
        self.assertEqual(row["verdict"], "FAIL")
        self.assertIn("no video stream", row["reason"])

    def test_no_audio_warns_naming_the_downstream_gate(self):
        row = QR["probe_clip"](self._clip(),
                               fake_runner(probe_json_with(audio=False)))
        self.assertEqual(row["verdict"], "WARN")
        self.assertIn("dialogue gate", row["reason"])

    def test_short_and_long_durations_fail_the_band(self):
        for dur in ("2.5", "90.0"):
            row = QR["probe_clip"](self._clip(),
                                   fake_runner(probe_json_with(dur=dur)))
            self.assertEqual(row["verdict"], "FAIL", dur)
            self.assertIn("duration", row["reason"])

    def test_unparseable_duration_fails_as_unplayable(self):
        row = QR["probe_clip"](self._clip(),
                               fake_runner(probe_json_with(dur="N/A")))
        self.assertEqual(row["verdict"], "FAIL")
        self.assertIn("duration", row["reason"])

    def test_slate_band_allows_the_short_title_card(self):
        # The title card is a ~4s slate BY DESIGN: inside the slate band,
        # outside the content-clip band. Both verdicts must agree with that.
        p = self._clip("title-card.mp4")
        ok = QR["probe_clip"](p, fake_runner(probe_json_with(dur="4.0")),
                              kind="slate")
        bad = QR["probe_clip"](p, fake_runner(probe_json_with(dur="4.0")))
        self.assertEqual(ok["verdict"], "OK")
        self.assertEqual(bad["verdict"], "FAIL")


class IntegrityTests(unittest.TestCase):
    def test_integrity_scans_slate_plus_clips_subdir(self):
        # Layout contract (first live run caught the wrong path): content clips
        # live in <ep>/clips/, the slate sits beside that directory.
        with tempfile.TemporaryDirectory(prefix="qcr_ep_") as td:
            ep = Path(td) / "S9E9"
            (ep / "clips").mkdir(parents=True)
            (ep / "title-card.mp4").write_bytes(b"x" * 10)
            for name in ("E9-02.mp4", "E9-01.mp4"):
                (ep / "clips" / name).write_bytes(b"x" * 10)
            rows = QR["integrity"]("S9E9", root=Path(td),
                                   runner=fake_runner(probe_json_with(dur="10.0")))
            self.assertEqual([r["clip"] for r in rows],
                             ["title-card.mp4", "E9-01.mp4", "E9-02.mp4"])
            self.assertEqual(rows[0]["verdict"], "OK", "4s-class slate uses its own band")


class BoundaryFrameTests(unittest.TestCase):
    def test_frames_only_count_when_the_grab_succeeded(self):
        made = []

        def runner(cmd, timeout=120):
            # The ffmpeg call ends with the target png path; create it to
            # simulate a successful grab for the first two positions only.
            target = Path(cmd[-2]) if cmd[-1] == "-y" else None
            if target and len(made) < 2:
                target.write_bytes(b"png")
                made.append(target)
            return 0, "", ""

        with tempfile.TemporaryDirectory(prefix="qcr_frames_") as td:
            frames = QR["extract_boundary_frames"](Path("E1-01.mp4"), Path(td),
                                                   "ffmpeg", runner)
            self.assertEqual(len(frames), 2, "failed grabs must not be listed")


class ParallelExtractionTests(unittest.TestCase):
    def test_extract_rows_preserves_clip_order_despite_completion_order(self):
        # The parallel path must return rows in CLIP order even though the
        # thread pool completes out of order (the sheet layout depends on it).
        def runner(cmd, timeout=120):
            target = Path(cmd[-2]) if cmd[-1] == "-y" else None
            if target:
                target.write_bytes(b"png")
            return 0, "", ""

        clips = [Path(f"E1-0{i}.mp4") for i in (3, 1, 2)]
        with tempfile.TemporaryDirectory(prefix="qcr_rows_") as td:
            rows = QR["extract_rows"](clips, Path(td), "ffmpeg", runner, workers=3)
            self.assertEqual([c for c, _ in rows], clips)
            self.assertTrue(all(len(f) == 3 for _, f in rows))


if __name__ == "__main__":
    unittest.main()
