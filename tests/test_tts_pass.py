"""Contract tests for production/tts_pass.py (v1.8.22).

Pure seams pinned with faked synth + faked concat (patched through
func.__globals__ — the runpy copy gotcha from v1.8.21 is recorded in fleet
memory; never rebind the returned runpy dict). The real edge-tts/ffmpeg path
is exercised by the live S1E1 run, not the suite.
"""
import json
import runpy
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
TT = runpy.run_path(str(REPO / "production" / "tts_pass.py"))


def fake_synth(ok=True):
    def _synth(text, voice, rate, pitch, out_path):
        if not ok:
            raise RuntimeError("synth exploded")
        out_path.write_bytes(b"RIFFfake")
    return _synth


class SplitDialogueTests(unittest.TestCase):
    def test_multi_speaker_cell_splits_in_order(self):
        cell = "BOB: This is my dinner.\nLUM: That's a crime."
        self.assertEqual(TT["split_dialogue"](cell),
                         [("BOB", "This is my dinner."), ("LUM", "That's a crime.")])

    def test_ai_voice_parenthetical_is_stripped_from_the_speaker_key(self):
        cell = ("AI VOICE (cheerful smart-speaker voice): Would you like me?\n"
                "BOB: ...How does it KNOW?")
        lines = TT["split_dialogue"](cell)
        self.assertEqual(lines[0][0], "AI VOICE")
        self.assertEqual(lines[1][0], "BOB")

    def test_empty_and_unlabelled_cells_yield_nothing(self):
        self.assertEqual(TT["split_dialogue"](""), [])
        self.assertEqual(TT["split_dialogue"]("just narration, no speaker"), [])


class VoiceMapTests(unittest.TestCase):
    def _write(self, td, payload):
        p = Path(td) / "voice_map.json"
        p.write_text(payload if isinstance(payload, str)
                     else json.dumps(payload), encoding="utf-8")
        return p

    def test_note_keys_are_skipped_and_defaults_applied(self):
        with tempfile.TemporaryDirectory(prefix="tt_map_") as td:
            p = self._write(td, {"_note": "hi", "BOB": {"voice": "v1"}})
            vmap = TT["load_voice_map"](p)
        self.assertEqual(vmap, {"BOB": {"voice": "v1", "rate": "+0%",
                                        "pitch": "+0Hz"}})

    def test_missing_file_raises_a_named_error(self):
        with tempfile.TemporaryDirectory(prefix="tt_map_") as td:
            with self.assertRaises(ValueError) as ctx:
                TT["load_voice_map"](Path(td) / "nope.json")
        self.assertIn("unreadable", str(ctx.exception))

    def test_invalid_json_raises_a_named_error(self):
        with tempfile.TemporaryDirectory(prefix="tt_map_") as td:
            p = self._write(td, "{not json")
            with self.assertRaises(ValueError) as ctx:
                TT["load_voice_map"](p)
        self.assertIn("not valid JSON", str(ctx.exception))

    def test_entry_without_voice_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="tt_map_") as td:
            p = self._write(td, {"BOB": {"rate": "+1%"}})
            with self.assertRaises(ValueError) as ctx:
                TT["load_voice_map"](p)
        self.assertIn("voice", str(ctx.exception))


class ClipRowsTests(unittest.TestCase):
    def test_dialogue_rows_only_and_garbage_duration_falls_back(self):
        with tempfile.TemporaryDirectory(prefix="tt_ep_") as td:
            ep = Path(td) / "S9E9"
            ep.mkdir()
            (ep / "shotlist.csv").write_text(
                "clip_id,dialogue,duration_s\n"
                "E9-01,,10\n"                                  # visual: skipped
                'E9-02,"BOB: hi\nLUM: bye",nonsense\n',        # garbage duration
                encoding="utf-8")
            rows = TT["clip_rows"]("S9E9", root=Path(td))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["clip_id"], "E9-02")
        self.assertEqual(rows[0]["duration_s"], 10.0, "garbage falls back to default")

    def test_missing_shotlist_raises_a_named_error(self):
        with tempfile.TemporaryDirectory(prefix="tt_ep_") as td:
            with self.assertRaises(ValueError) as ctx:
                TT["clip_rows"]("S9E9", root=Path(td))
        self.assertIn("shotlist unreadable", str(ctx.exception))


class RenderTrackTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="tt_render_")
        self.addCleanup(self._tmp.cleanup)
        self.out = Path(self._tmp.name)
        # concat_wavs shells out to ffmpeg — fake it at the module seam.
        g = TT["render_track"].__globals__
        self._orig_concat = g["concat_wavs"]
        g["concat_wavs"] = lambda parts, target, gap: target.write_bytes(b"WAV")
        # dict.__setitem__, NOT setattr: __globals__ is a dict (setattr on it
        # raises AttributeError at cleanup and poisons every test in the class).
        self.addCleanup(g.__setitem__, "concat_wavs", self._orig_concat)

    def _row(self):
        return {"clip_id": "E9-02",
                "lines": [("BOB", "hi"), ("LUM", "bye")], "duration_s": 10}

    def test_all_lines_ok_writes_a_track(self):
        vmap = {"BOB": {"voice": "v1"}, "LUM": {"voice": "v2"}}
        result = TT["render_track"](self._row(), vmap, self.out, fake_synth())
        self.assertTrue(all(s.endswith(": ok") for s in result["statuses"]))
        self.assertIsNotNone(result["track"])

    def test_failing_line_is_recorded_but_does_not_sink_the_rest(self):
        vmap = {"BOB": {"voice": "v1"}, "LUM": {"voice": "v2"}}
        result = TT["render_track"](self._row(), vmap, self.out,
                                    fake_synth(ok=False))
        self.assertTrue(all(s.startswith("error:") or "error:" in s
                            for s in result["statuses"]))
        self.assertIsNone(result["track"], "no track when nothing rendered")

    def test_speaker_without_a_voice_map_entry_is_named(self):
        vmap = {"BOB": {"voice": "v1"}}
        result = TT["render_track"](self._row(), vmap, self.out, fake_synth())
        self.assertIn("no voice-map entry", result["statuses"][1])
        self.assertEqual(result["statuses"][0], "line 1 (BOB): ok")
        self.assertIsNotNone(result["track"], "BOB's line still renders")

    def test_missing_output_is_not_counted_as_rendered(self):
        def synth(text, voice, rate, pitch, out_path):
            pass  # writes nothing

        vmap = {"BOB": {"voice": "v1"}, "LUM": {"voice": "v2"}}
        result = TT["render_track"](self._row(), vmap, self.out, synth)
        self.assertTrue(all("missing-output" in s for s in result["statuses"]))
        self.assertIsNone(result["track"])


if __name__ == "__main__":
    unittest.main()
