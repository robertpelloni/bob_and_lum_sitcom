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


class MixAllTests(unittest.TestCase):
    """Pairing contract for the full mix pass: explicit, fail-visible."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="tt_mix_")
        self.addCleanup(self._tmp.cleanup)
        self.ep = Path(self._tmp.name) / "S9E9"
        (self.ep / "clips").mkdir(parents=True)
        (self.ep / "audio").mkdir()
        self._calls = []
        g = TT["mix_all"].__globals__
        self._orig = g["demo_mix"]
        g["demo_mix"] = lambda ep, cid, root, mode="replace", out=None: (
            self._calls.append(cid) or (out or Path(f"{cid}_mixed.mp4")))
        self.addCleanup(g.__setitem__, "demo_mix", self._orig)

    def _shotlist(self, ids):
        rows = "\n".join(f'{i},"BOB: hi",10' for i in ids)
        (self.ep / "shotlist.csv").write_text(
            "clip_id,dialogue,duration_s\n" + rows + "\n", encoding="utf-8")

    def _touch(self, folder, cid, suffix):
        (self.ep / folder / f"{cid}{suffix}").write_bytes(b"x")

    def test_pairing_is_explicit_mixed_pending_or_missing(self):
        self._shotlist(["E9-01", "E9-02", "E9-03"])
        self._touch("clips", "E9-01", ".mp4")   # clip + track -> mixed
        self._touch("audio", "E9-01", ".wav")
        self._touch("audio", "E9-02", ".wav")   # track only -> clip-pending
        self._touch("clips", "E9-03", ".mp4")   # clip only -> track-missing
        results = TT["mix_all"]("S9E9", root=Path(self._tmp.name))
        by_id = {r["clip_id"]: r["status"] for r in results}
        self.assertEqual(by_id, {"E9-01": "mixed", "E9-02": "clip-pending",
                                 "E9-03": "track-missing"})
        self.assertEqual(self._calls, ["E9-01"], "only complete pairs mix")

    def test_mix_failure_is_recorded_per_clip_not_raised(self):
        self._shotlist(["E9-01", "E9-02"])
        for cid in ("E9-01", "E9-02"):
            self._touch("clips", cid, ".mp4")
            self._touch("audio", cid, ".wav")

        def boom(ep, cid, root, mode="replace", out=None):
            raise RuntimeError("ffmpeg died")

        g = TT["mix_all"].__globals__
        g["demo_mix"] = boom
        results = TT["mix_all"]("S9E9", root=Path(self._tmp.name))
        self.assertTrue(all(r["status"].startswith("error:") for r in results))
        self.assertEqual(len(results), 2, "one row per clip, none dropped")


class MixCommandTests(unittest.TestCase):
    """The measured double-dialogue fix: mix policy is explicit and pure."""

    def test_replace_mode_maps_only_the_tts_track_as_audio(self):
        cmd = TT["mix_command"](Path("c.mp4"), Path("t.wav"), Path("o.mp4"))
        self.assertIn("[1:a]acopy[out]", cmd)
        self.assertNotIn("amix", " ".join(cmd), "replace must not mix in clip audio")
        self.assertEqual(cmd[-1], "-y")

    def test_overlay_mode_keeps_the_ducked_clip_audio_mix(self):
        cmd = TT["mix_command"](Path("c.mp4"), Path("t.wav"), Path("o.mp4"),
                                mode="overlay")
        joined = " ".join(cmd)
        self.assertIn("amix=inputs=2", joined)
        self.assertIn("volume=0.3", joined)

    def test_unknown_mode_is_rejected_loudly(self):
        with self.assertRaises(ValueError) as ctx:
            TT["mix_command"](Path("c.mp4"), Path("t.wav"), Path("o.mp4"),
                              mode="banana")
        self.assertIn("banana", str(ctx.exception))


class VerifyTracksTests(unittest.TestCase):
    """The staged TTS audio faces the SAME dialogue gate as generated clips."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="tt_verify_")
        self.addCleanup(self._tmp.cleanup)
        self.ep = Path(self._tmp.name) / "S9E9"
        (self.ep / "audio").mkdir(parents=True)
        (self.ep / "shotlist.csv").write_text(
            "clip_id,dialogue,duration_s\n"
            'E9-01,"BOB: This is my dinner.",10\n'
            "E9-02,\"LUM: That's a crime.\",10\n"
            'E9-03,"BOB: unsaid line",10\n',
            encoding="utf-8")

    def test_pass_fail_and_track_missing_are_explicit(self):
        (self.ep / "audio" / "E9-01.wav").write_bytes(b"x")   # good transcript
        (self.ep / "audio" / "E9-02.wav").write_bytes(b"x")   # garbled transcript

        def backend(path):
            return ("this is my dinner" if "E9-01" in path
                    else "unintelligible static noise")

        results = TT["verify_tracks"]("S9E9", root=Path(self._tmp.name),
                                      backend=backend)
        by_id = {r["clip_id"]: r for r in results}
        self.assertEqual(by_id["E9-01"]["status"], "PASS")
        self.assertEqual(by_id["E9-02"]["status"], "FAIL")
        self.assertEqual(by_id["E9-03"]["status"], "track-missing")
        self.assertGreater(by_id["E9-01"]["score"], by_id["E9-02"]["score"])

    def test_backend_errors_are_recorded_not_raised(self):
        (self.ep / "audio" / "E9-01.wav").write_bytes(b"x")

        def boom(path):
            raise RuntimeError("STT backend died")

        results = TT["verify_tracks"]("S9E9", root=Path(self._tmp.name),
                                      backend=boom)
        self.assertTrue(r["status"].startswith("error:") for r in results)
        self.assertEqual(results[0]["score"], None)

    def test_expected_text_joins_all_speaker_lines(self):
        (self.ep / "shotlist.csv").write_text(
            "clip_id,dialogue,duration_s\n"
            'E9-01,"BOB: one\nLUM: two",10\n', encoding="utf-8")
        (self.ep / "audio" / "E9-01.wav").write_bytes(b"x")
        seen = {}
        def backend(path):
            seen["x"] = True
            return "one two"
        results = TT["verify_tracks"]("S9E9", root=Path(self._tmp.name),
                                      backend=backend)
        self.assertEqual(results[0]["status"], "PASS",
                         "both speaker lines must count as expected text")


class VerifyModeSemanticsTests(unittest.TestCase):
    def test_verify_mode_never_calls_the_synth_pass(self):
        # First live --verify run re-rendered first and failed every line on
        # the STT runtime (no edge_tts there). --verify is READ-ONLY.
        calls = {"render": 0}
        g = TT["main"].__globals__
        orig = g["render_track"]
        g["render_track"] = lambda *a, **k: calls.__setitem__("render", calls["render"] + 1)
        self.addCleanup(g.__setitem__, "render_track", orig)
        orig_verify = g["verify_tracks"]
        g["verify_tracks"] = lambda *a, **k: []
        self.addCleanup(g.__setitem__, "verify_tracks", orig_verify)
        TT["main"](["--episode", "S9E9", "--verify"])
        self.assertEqual(calls["render"], 0, "verify must not synthesize")


class EmitMixedTests(unittest.TestCase):
    """Assembly-ready naming: emit_dir writes <clip_id>.mp4, not _mixed names."""

    def test_emit_dir_writes_clean_names_for_the_assembler(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="tt_emit_")
        self.addCleanup(self._tmp.cleanup)
        ep = Path(self._tmp.name) / "S9E9"
        (ep / "clips").mkdir(parents=True)
        (ep / "audio").mkdir()
        (ep / "clips" / "E9-01.mp4").write_bytes(b"x")
        (ep / "audio" / "E9-01.wav").write_bytes(b"x")
        (ep / "shotlist.csv").write_text(
            "clip_id,dialogue,duration_s\nE9-01,\"BOB: hi\",10\n", encoding="utf-8")

        written = {}
        g = TT["mix_all"].__globals__
        orig = g["demo_mix"]
        def fake_mix(ep_name, cid, root, mode="replace", out=None):
            target = out or (Path(self._tmp.name) / "S9E9" / "demo" / f"{cid}_mixed.mp4")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"mp4")
            written[cid] = target
            return target
        g["demo_mix"] = fake_mix
        self.addCleanup(g.__setitem__, "demo_mix", orig)

        results = TT["mix_all"]("S9E9", root=Path(self._tmp.name),
                                emit_dir="clips_tts")
        self.assertEqual(results[0]["status"], "mixed")
        self.assertEqual(written["E9-01"],
                         Path(self._tmp.name) / "S9E9" / "clips_tts" / "E9-01.mp4")
        self.assertTrue(written["E9-01"].exists())


if __name__ == "__main__":
    unittest.main()
