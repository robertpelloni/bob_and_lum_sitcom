"""Contract tests for clip_custody.py — watched-folder ingest must not invent.

Why: every recovery so far has been a manual copy from Downloads into clips/.
The custody chain is only safe if it (1) never invents a clip id from a
filename, (2) refuses zero-byte / wrong-spec files, (3) never overwrites an
existing different clip without an explicit --force backup, and (4) never
invents a provider sidecar. Those four rules are pinned here.

Conventions (repo, MEMORY): patch through `func.__globals__` — `runpy.run_path`
returns a COPY, so rebinding the returned dict does nothing. Media probes are
faked; no ffprobe, no network, no real Downloads folder.
"""
import json
import pathlib
import runpy
import tempfile
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
cc = types.SimpleNamespace(**runpy.run_path(str(ROOT / "production" / "clip_custody.py")))
# clip_custody imports gen_driver as a real sibling module; share that instance
# so sandboxed path constants land in the same globals write_clip_meta reads.
gd = cc.gen_driver

PROBE_OK = {
    "ok": True, "reason": "", "duration_s": 10.0,
    "width": 1280, "height": 720, "has_audio": True,
}


def fake_probe(**overrides):
    base = dict(PROBE_OK)
    base.update(overrides)
    return base


class MatchClipIdTests(unittest.TestCase):
    def test_exact_stem(self):
        self.assertEqual(cc.match_clip_id("E1-01.mp4", ["E1-01", "E1-02"]), "E1-01")

    def test_embedded_in_longer_name(self):
        self.assertEqual(cc.match_clip_id("take_E1-01_v2.mp4", ["E1-01"]), "E1-01")

    def test_longest_id_wins(self):
        ids = ["E1-1", "E1-11"]
        self.assertEqual(cc.match_clip_id("E1-11.mp4", ids), "E1-11")
        self.assertEqual(cc.match_clip_id("E1-1.mp4", ids), "E1-1")

    def test_uuid_soup_matches_nothing(self):
        self.assertIsNone(cc.match_clip_id(
            "6b6f4d2d-8c2a-4e11-9f3b-0a1b2c3d4e5f.mp4", ["E1-01", "E1-02"]))

    def test_alnum_boundary_blocks_partial(self):
        # E1-01 must not match inside XE1-01Y or E1-011
        self.assertIsNone(cc.match_clip_id("XE1-01Y.mp4", ["E1-01"]))
        self.assertIsNone(cc.match_clip_id("E1-011.mp4", ["E1-01"]))
        self.assertIsNone(cc.match_clip_id("E1-01x.mp4", ["E1-01"]))

    def test_hyphen_and_underscore_are_boundaries(self):
        self.assertEqual(cc.match_clip_id("clip-E1-01-final.mp4", ["E1-01"]), "E1-01")
        self.assertEqual(cc.match_clip_id("E1-01_take.mp4", ["E1-01"]), "E1-01")

    def test_empty_id_list(self):
        self.assertIsNone(cc.match_clip_id("E1-01.mp4", []))

    def test_no_forced_guess_from_episode_prefix(self):
        self.assertIsNone(cc.match_clip_id("S1E1_master.mp4", ["E1-01", "E1-02"]))


class ProbeMediaTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = pathlib.Path(self._td.name)
        self.src = self.dir / "x.mp4"

    def _runner(self, rc=0, stdout="", stderr=""):
        def run(cmd, timeout=60):
            return rc, stdout, stderr
        return run

    def test_missing_file(self):
        out = cc.probe_media(self.dir / "nope.mp4", runner=self._runner())
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "missing or zero-byte")

    def test_zero_byte(self):
        self.src.write_bytes(b"")
        out = cc.probe_media(self.src, runner=self._runner())
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "missing or zero-byte")

    def test_ffprobe_nonzero_rc(self):
        self.src.write_bytes(b"x")
        out = cc.probe_media(self.src, runner=self._runner(rc=2, stderr="boom"))
        self.assertFalse(out["ok"])
        self.assertIn("ffprobe failed", out["reason"])

    def test_non_json_output(self):
        self.src.write_bytes(b"x")
        out = cc.probe_media(self.src, runner=self._runner(rc=0, stdout="not json"))
        self.assertFalse(out["ok"])
        self.assertIn("non-JSON", out["reason"])

    def test_no_video_stream(self):
        self.src.write_bytes(b"x")
        payload = json.dumps({
            "format": {"duration": "10.0"},
            "streams": [{"codec_type": "audio"}],
        })
        out = cc.probe_media(self.src, runner=self._runner(stdout=payload))
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no video stream")

    def test_unparseable_duration(self):
        self.src.write_bytes(b"x")
        payload = json.dumps({
            "format": {"duration": "n/a"},
            "streams": [{"codec_type": "video", "width": 1280, "height": 720}],
        })
        out = cc.probe_media(self.src, runner=self._runner(stdout=payload))
        self.assertFalse(out["ok"])
        self.assertIn("duration", out["reason"])

    def test_happy_path_with_audio(self):
        self.src.write_bytes(b"x")
        payload = json.dumps({
            "format": {"duration": "10.5"},
            "streams": [
                {"codec_type": "video", "width": 1280, "height": 720},
                {"codec_type": "audio"},
            ],
        })
        out = cc.probe_media(self.src, runner=self._runner(stdout=payload))
        self.assertTrue(out["ok"])
        self.assertEqual(out["duration_s"], 10.5)
        self.assertEqual(out["width"], 1280)
        self.assertEqual(out["height"], 720)
        self.assertTrue(out["has_audio"])

    def test_happy_path_without_audio(self):
        self.src.write_bytes(b"x")
        payload = json.dumps({
            "format": {"duration": "4.0"},
            "streams": [{"codec_type": "video", "width": 1280, "height": 720}],
        })
        out = cc.probe_media(self.src, runner=self._runner(stdout=payload))
        self.assertTrue(out["ok"])
        self.assertFalse(out["has_audio"])


class CustodySandbox(unittest.TestCase):
    """Temp repo + Downloads, with gen_driver/clip_custody path constants patched."""

    ROWS = [
        {"clip_id": "E1-00", "kind": "title card",
         "generator": "ffmpeg local (no inference)", "duration_s": "4.0"},
        {"clip_id": "E1-01", "kind": "dialogue", "generator": "", "duration_s": "10"},
        {"clip_id": "E1-11", "kind": "dialogue",
         "generator": "Google Gemini video (Omni)", "duration_s": "8"},
    ]

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = pathlib.Path(self._td.name)
        self.ep = self.root / "production" / "S1E1"
        (self.ep / "clips").mkdir(parents=True)
        self.dl = self.root / "Downloads"
        self.dl.mkdir()

        g = gd.load_shotlist.__globals__
        self._saved_gd = {k: g.get(k) for k in ("REPO_ROOT", "EPS_ROOT", "CONFIG_PATH")}
        g["REPO_ROOT"] = self.root
        g["EPS_ROOT"] = self.root / "production"
        g["CONFIG_PATH"] = self.root / "production" / "provider_config.json"
        self.addCleanup(self._restore_gd)

        self._ccg = cc.classify_file.__globals__
        self._saved_cc_repo = self._ccg.get("REPO_ROOT")
        self._ccg["REPO_ROOT"] = self.root
        self.addCleanup(self._restore_cc)

        self._orig_probe = self._ccg.get("probe_media")
        self.addCleanup(lambda: self._ccg.__setitem__("probe_media", self._orig_probe))

        self.write_shotlist(self.ROWS)

    def _restore_gd(self):
        g = gd.load_shotlist.__globals__
        g.update(self._saved_gd)

    def _restore_cc(self):
        self._ccg["REPO_ROOT"] = self._saved_cc_repo

    def write_shotlist(self, rows):
        hdr = "clip_id,kind,generator,duration_s"
        lines = [hdr]
        for r in rows:
            lines.append(",".join([
                r["clip_id"], r["kind"], r.get("generator", ""), r.get("duration_s", ""),
            ]))
        (self.ep / "shotlist.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def install_probe(self, **overrides):
        verdict = fake_probe(**overrides)
        self._ccg["probe_media"] = lambda path, runner=None: dict(verdict)

    def drop(self, name, content=b"clip-bytes"):
        p = self.dl / name
        p.write_bytes(content)
        return p

    def sidecar(self, clip_id):
        p = self.ep / "clips_meta" / f"{clip_id}.json"
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8"))


class ClassifyFileTests(CustodySandbox):
    def test_unmatched_uuid(self):
        self.install_probe()
        plan = cc.classify_file(self.drop("6b6f4d2d-8c2a-4e11-9f3b-0a1b2c3d4e5f.mp4"),
                                "S1E1")
        self.assertEqual(plan["action"], "unmatched")
        self.assertIsNone(plan["clip_id"])
        self.assertIn("--as", plan["reason"])

    def test_reject_wrong_resolution(self):
        self.install_probe(width=1920, height=1080)
        plan = cc.classify_file(self.drop("E1-01.mp4"), "S1E1")
        self.assertEqual(plan["action"], "reject")
        self.assertIn("1920x1080", plan["reason"])

    def test_reject_duration_fail(self):
        # shotlist says 10s; 45s is not a plausible take
        self.install_probe(duration_s=45.0)
        plan = cc.classify_file(self.drop("E1-01.mp4"), "S1E1")
        self.assertEqual(plan["action"], "reject")
        self.assertIn("delta", plan["reason"])

    def test_warn_duration_but_still_ingest(self):
        self.install_probe(duration_s=13.0)
        plan = cc.classify_file(self.drop("E1-01.mp4"), "S1E1")
        self.assertEqual(plan["action"], "ingest")
        self.assertTrue(any("duration" in w for w in plan["warns"]))

    def test_warn_missing_audio(self):
        self.install_probe(has_audio=False)
        plan = cc.classify_file(self.drop("E1-01.mp4"), "S1E1")
        self.assertEqual(plan["action"], "ingest")
        self.assertTrue(any("audio" in w for w in plan["warns"]))

    def test_ingest_happy_path(self):
        self.install_probe()
        plan = cc.classify_file(self.drop("E1-01.mp4"), "S1E1")
        self.assertEqual(plan["action"], "ingest")
        self.assertEqual(plan["clip_id"], "E1-01")
        self.assertEqual(plan["reason"], "verified")
        self.assertEqual(pathlib.Path(plan["dst"]),
                         self.ep / "clips" / "E1-01.mp4")

    def test_title_card_dst_is_episode_root(self):
        self.install_probe(duration_s=4.0)
        plan = cc.classify_file(self.drop("E1-00.mp4"), "S1E1")
        self.assertEqual(plan["action"], "ingest")
        self.assertEqual(pathlib.Path(plan["dst"]), self.ep / "title-card.mp4")

    def test_already_present_identical(self):
        self.install_probe()
        src = self.drop("E1-01.mp4", b"same-bytes")
        dst = self.ep / "clips" / "E1-01.mp4"
        dst.write_bytes(b"same-bytes")
        plan = cc.classify_file(src, "S1E1")
        self.assertEqual(plan["action"], "already-present")

    def test_conflict_different_hash(self):
        self.install_probe()
        src = self.drop("E1-01.mp4", b"new-bytes")
        dst = self.ep / "clips" / "E1-01.mp4"
        dst.write_bytes(b"old-bytes")
        plan = cc.classify_file(src, "S1E1")
        self.assertEqual(plan["action"], "conflict")
        self.assertIn("DIFFERENT hash", plan["reason"])
        # the existing clip is untouched
        self.assertEqual(dst.read_bytes(), b"old-bytes")

    def test_reject_zero_byte_source(self):
        self._ccg["probe_media"] = cc.probe_media.__globals__["probe_media"]
        # real probe path: zero-byte is refused without ffprobe
        plan = cc.classify_file(self.drop("E1-01.mp4", b""), "S1E1")
        self.assertEqual(plan["action"], "reject")
        self.assertIn("zero-byte", plan["reason"])


class IngestOneTests(CustodySandbox):
    def test_ingest_files_and_records_provider(self):
        self.install_probe()
        src = self.drop("E1-01.mp4", b"payload-A")
        plan = cc.classify_file(src, "S1E1")
        out = cc.ingest_one(plan, "muse-video", note="manual drop")
        self.assertEqual(out["action"], "filed")
        self.assertFalse(src.exists())
        dst = self.ep / "clips" / "E1-01.mp4"
        self.assertEqual(dst.read_bytes(), b"payload-A")
        meta = self.sidecar("E1-01")
        self.assertEqual(meta["provider_id"], "muse-video")
        self.assertEqual(meta["provider_label"],
                         gd.PROVIDERS["muse-video"]["display_label"])
        self.assertFalse(meta["claims_gemini"])

    def test_no_provider_leaves_unlabeled(self):
        self.install_probe()
        src = self.drop("E1-01.mp4", b"payload-B")
        plan = cc.classify_file(src, "S1E1")
        out = cc.ingest_one(plan, None)
        self.assertEqual(out["action"], "filed")
        self.assertIsNone(out.get("provider_id"))
        self.assertIsNone(self.sidecar("E1-01"))
        self.assertTrue(any("gen_driver.py --record" in w for w in out["warns"]))

    def test_shotlist_generator_cell_is_classified(self):
        self.install_probe(duration_s=8.0)
        src = self.drop("E1-11.mp4", b"payload-C")
        plan = cc.classify_file(src, "S1E1")
        out = cc.ingest_one(plan, None)
        self.assertEqual(out["action"], "filed")
        meta = self.sidecar("E1-11")
        self.assertEqual(meta["provider_id"], "gemini-video")
        self.assertTrue(meta["claims_gemini"])

    def test_filename_never_invents_provider(self):
        # a Gemini-looking filename with an empty shotlist cell must stay unlabeled
        self.install_probe()
        src = self.drop("gemini_veo_render_E1-01.mp4", b"payload-D")
        plan = cc.classify_file(src, "S1E1")
        self.assertEqual(plan["clip_id"], "E1-01")
        out = cc.ingest_one(plan, None)
        self.assertEqual(out["action"], "filed")
        self.assertIsNone(out.get("provider_id"))
        self.assertIsNone(self.sidecar("E1-01"))

    def test_refuses_non_ingest_without_force(self):
        self.install_probe()
        src = self.drop("E1-01.mp4", b"payload-E")
        plan = cc.classify_file(src, "S1E1")
        plan["action"] = "reject"
        out = cc.ingest_one(plan, "muse-video")
        self.assertEqual(out["action"], "reject")
        self.assertTrue(src.exists())
        self.assertFalse((self.ep / "clips" / "E1-01.mp4").exists())

    def test_force_conflict_backs_up_then_files(self):
        self.install_probe()
        src = self.drop("E1-01.mp4", b"new-content")
        dst = self.ep / "clips" / "E1-01.mp4"
        dst.write_bytes(b"old-content")
        plan = cc.classify_file(src, "S1E1")
        self.assertEqual(plan["action"], "conflict")
        out = cc.ingest_one(plan, "ffmpeg-local", force=True)
        self.assertEqual(out["action"], "filed")
        self.assertEqual(dst.read_bytes(), b"new-content")
        bak = self.ep / "clips" / "E1-01.mp4.pre-custody.bak"
        self.assertTrue(bak.exists())
        self.assertEqual(bak.read_bytes(), b"old-content")
        self.assertTrue(any("backed up" in w for w in out["warns"]))
        meta = self.sidecar("E1-01")
        self.assertEqual(meta["provider_id"], "ffmpeg-local")

    def test_conflict_without_force_leaves_existing_alone(self):
        self.install_probe()
        src = self.drop("E1-01.mp4", b"new-content")
        dst = self.ep / "clips" / "E1-01.mp4"
        dst.write_bytes(b"old-content")
        plan = cc.classify_file(src, "S1E1")
        out = cc.ingest_one(plan, "muse-video", force=False)
        self.assertEqual(out["action"], "conflict")
        self.assertEqual(dst.read_bytes(), b"old-content")
        self.assertTrue(src.exists())
        self.assertIsNone(self.sidecar("E1-01"))


class ScanAndFormatTests(CustodySandbox):
    def test_scan_empty_folder(self):
        self.assertEqual(cc.scan(self.dl, "S1E1"), [])

    def test_scan_missing_folder_raises(self):
        with self.assertRaises(SystemExit):
            cc.scan(self.root / "nope", "S1E1")

    def test_scan_skips_non_mp4(self):
        self.drop("notes.txt", b"hi")
        self.install_probe()
        self.assertEqual(cc.scan(self.dl, "S1E1"), [])

    def test_format_plan_empty(self):
        self.assertEqual(cc.format_plan([]), "no .mp4 files in the watched folder")

    def test_format_plan_lists_actions(self):
        self.install_probe()
        plans = [cc.classify_file(self.drop("E1-01.mp4"), "S1E1")]
        text = cc.format_plan(plans)
        self.assertIn("ingest", text)
        self.assertIn("E1-01", text)


if __name__ == "__main__":
    unittest.main()
