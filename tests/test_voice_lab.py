"""Contract tests for production/voice_lab.py (v1.8.21).

The pure seams (render plan, filename safety, HTML packaging) are pinned here
with a faked synth — same convention as the rest of the production tools. The
real edge-tts render is exercised by the live run, not the suite.
"""
import runpy
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
VL = runpy.run_path(str(REPO / "production" / "voice_lab.py"))


class SamplePlanTests(unittest.TestCase):
    def test_plan_is_voice_times_character_with_canon_presets(self):
        rows = VL["sample_rows"](VL["CANDIDATES"], VL["LINES"], VL["PRESETS"])
        self.assertEqual(len(rows), len(VL["CANDIDATES"]) * len(VL["LINES"]))
        by_key = {(r["voice"], r["character"]): r for r in rows}
        bob = by_key[("en-US-GuyNeural", "BOB")]
        lum = by_key[("en-US-GuyNeural", "LUM")]
        self.assertEqual(bob["rate"], VL["PRESETS"]["BOB"]["rate"])
        self.assertEqual(lum["pitch"], VL["PRESETS"]["LUM"]["pitch"])
        self.assertEqual(bob["file"], "en-us-guyneural__bob.wav")
        self.assertEqual(lum["file"], "en-us-guyneural__lum.wav")

    def test_pick_candidates_accepts_the_short_name_humans_type(self):
        # First live run taught this: asking for "Davis" matched NOTHING
        # (exit 2) because the filter only knew full names. Short names,
        # full names, and safe names must all work, case-insensitively.
        picks = VL["pick_candidates"](VL["CANDIDATES"], "davis,Tony")
        self.assertEqual([VL["short_name"](v) for v in picks], ["davis", "tony"])
        picks = VL["pick_candidates"](VL["CANDIDATES"], "en-US-GuyNeural")
        self.assertEqual(picks, ["en-US-GuyNeural"])
        self.assertEqual(VL["pick_candidates"](VL["CANDIDATES"], "nobody"), [])

    def test_short_name_strips_locale_and_neural_suffix(self):
        self.assertEqual(VL["short_name"]("en-US-DavisNeural"), "davis")
        self.assertEqual(VL["short_name"]("en-GB-RyanNeural"), "ryan")

    def test_safe_name_is_filesystem_safe_and_stable(self):
        self.assertEqual(VL["safe_name"]("en-US-GuyNeural"), "en-us-guyneural")
        self.assertEqual(VL["safe_name"]("weird name/..!"), "weird-name")

    def test_every_line_set_is_real_canon_text(self):
        # Guard against empty lines sneaking into renders (a blank WAV would
        # still "render ok" and quietly pollute the creative call).
        for char, texts in VL["LINES"].items():
            self.assertTrue(texts, char)
            for t in texts:
                self.assertTrue(t.strip(), char)


class RenderTests(unittest.TestCase):
    # Patch SAMPLES_DIR through render.__globals__, NOT the runpy dict: runpy.
    # run_path returns a COPY of the namespace (verified: `VL is
    # VL["render"].__globals__` is False), so rebinding VL["SAMPLES_DIR"] never
    # reaches the function — the tests then wrote fake WAVs into the REAL
    # samples dir (caught when a status said "ok" for a file that did not
    # exist in the temp dir). This is the repo's true __globals__-patching
    # convention.
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="vl_test_")
        self.addCleanup(self._tmp.cleanup)
        self._orig = VL["render"].__globals__["SAMPLES_DIR"]
        VL["render"].__globals__["SAMPLES_DIR"] = Path(self._tmp.name)
        self.addCleanup(self._restore)

    def _restore(self):
        VL["render"].__globals__["SAMPLES_DIR"] = self._orig

    def test_render_records_status_and_survives_a_failing_voice(self):
        calls = []

        def synth(text, voice, rate, pitch, out_path):
            calls.append((voice, out_path.name))
            if "Davis" in voice:
                raise RuntimeError("synth exploded")
            out_path.write_bytes(b"RIFFfake")

        rows = VL["sample_rows"](["en-US-GuyNeural", "en-US-DavisNeural"],
                                 VL["LINES"], VL["PRESETS"])
        out = VL["render"](rows, synth)
        guy = [r for r in out if "Guy" in r["voice"]]
        davis = [r for r in out if "Davis" in r["voice"]]
        self.assertTrue(all(r["status"] == "ok" for r in guy))
        self.assertTrue(all(r["status"].startswith("error:") for r in davis))
        self.assertEqual(len(calls), 4, "one call per row, failures still counted")

    def test_missing_output_is_flagged_not_assumed_ok(self):
        def synth(text, voice, rate, pitch, out_path):
            pass  # writes nothing: the tool must notice

        rows = VL["sample_rows"](["en-US-GuyNeural"], VL["LINES"], VL["PRESETS"])
        out = VL["render"](rows, synth)
        self.assertTrue(all(r["status"] == "missing-output" for r in out))


class HtmlPackagingTests(unittest.TestCase):
    def test_page_lists_every_sample_with_audio_and_canon(self):
        rows = VL["sample_rows"](VL["CANDIDATES"][:2], VL["LINES"], VL["PRESETS"])
        for r in rows:
            r["status"] = "ok"
        html = VL["render_html"](rows)
        for r in rows:
            self.assertIn(f'src="samples/{r["file"]}"', html)
        self.assertIn("Detroit-tinged", html, "BOB canon must be on the page")
        self.assertIn("deadpan", html, "LUM canon must be on the page")
        self.assertIn("audio controls", html)


if __name__ == "__main__":
    unittest.main()
