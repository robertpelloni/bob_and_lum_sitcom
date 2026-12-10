"""Contract tests for gen_driver.py — provider labelling must be machine-checked.

Why: the standing rule "never label non-Gemini output as Gemini" cannot live
only in memory. These tests pin (1) the provider registry and generator-cell
classifier, (2) the sidecar write-time refusal of a Gemini claim on a non-
Gemini provider, (3) the audit codes for unlabeled / disagreeing / mislabeled
clips, and (4) backfill refusing to invent a provider. No network, no browser.
"""
import json
import pathlib
import runpy
import tempfile
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
gd = types.SimpleNamespace(**runpy.run_path(str(ROOT / "production" / "gen_driver.py")))


class ClassifyTests(unittest.TestCase):
    def test_gemini_variants(self):
        for s in ('Google Gemini video (Omni, "Neon") — via Robert Chrome',
                  "gemini omni", "Veo 3.1 render"):
            self.assertEqual(gd.classify_generator_field(s), "gemini-video", s)

    def test_muse_is_not_gemini(self):
        self.assertEqual(gd.classify_generator_field("Muse Video pilot v3"), "muse-video")

    def test_ffmpeg_local(self):
        self.assertEqual(gd.classify_generator_field("ffmpeg local (no inference)"),
                         "ffmpeg-local")

    def test_kling(self):
        self.assertEqual(gd.classify_generator_field("Kling AI 1.6"), "kling")

    def test_empty_and_vague_return_none(self):
        self.assertIsNone(gd.classify_generator_field(""))
        self.assertIsNone(gd.classify_generator_field("   "))
        self.assertIsNone(gd.classify_generator_field("rendered by hand"))
        self.assertIsNone(gd.classify_generator_field(None))

    def test_claims_gemini_text(self):
        self.assertTrue(gd.claims_gemini_text("Gemini output"))
        self.assertTrue(gd.claims_gemini_text("Veo render"))
        self.assertFalse(gd.claims_gemini_text("Muse Video"))
        self.assertFalse(gd.claims_gemini_text(""))


class RegistryTests(unittest.TestCase):
    def test_known_providers_disagree_on_gemini_claim(self):
        self.assertTrue(gd.PROVIDERS["gemini-video"]["claims_gemini"])
        for pid in ("muse-video", "kling", "ffmpeg-local"):
            self.assertFalse(gd.PROVIDERS[pid]["claims_gemini"], pid)

    def test_unknown_provider_is_hard_stop(self):
        with self.assertRaises(SystemExit):
            gd.provider("sora-9000")

    def test_active_provider_defaults_and_reads_config(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = pathlib.Path(td) / "provider_config.json"
            saved = gd.active_provider_id.__globals__["CONFIG_PATH"]
            gd.active_provider_id.__globals__["CONFIG_PATH"] = cfg
            self.addCleanup(lambda: gd.active_provider_id.__globals__.update({"CONFIG_PATH": saved}))
            self.assertEqual(gd.active_provider_id(), "gemini-video")
            cfg.write_text(json.dumps({"active_provider": "kling"}), encoding="utf-8")
            self.assertEqual(gd.active_provider_id(), "kling")
            cfg.write_text(json.dumps({"active_provider": "nope"}), encoding="utf-8")
            with self.assertRaises(SystemExit):
                gd.active_provider_id()


class SidecarTests(unittest.TestCase):
    def _sandbox(self, td):
        root = pathlib.Path(td)
        ep = root / "production" / "S1E1"
        (ep / "clips").mkdir(parents=True)
        saved = gd.write_clip_meta.__globals__["REPO_ROOT"]
        gd.write_clip_meta.__globals__["REPO_ROOT"] = root
        # EPS_ROOT is derived at import; patch the derived path helpers' globals too
        for fn in (gd.shotlist_path, gd.clips_dir, gd.meta_dir, gd.meta_path,
                   gd.read_clip_meta, gd.write_clip_meta, gd.check_labels,
                   gd.backfill, gd.load_shotlist):
            g = fn.__globals__
            g["EPS_ROOT"] = root / "production"
        self.addCleanup(lambda: self._restore(saved))
        return ep

    def _restore(self, saved_root):
        gd.write_clip_meta.__globals__["REPO_ROOT"] = saved_root
        for fn in (gd.shotlist_path, gd.clips_dir, gd.meta_dir, gd.meta_path,
                   gd.read_clip_meta, gd.write_clip_meta, gd.check_labels,
                   gd.backfill, gd.load_shotlist):
            fn.__globals__["EPS_ROOT"] = saved_root / "production"

    def _shotlist(self, ep, rows):
        # rows: list of dicts with clip_id, kind, generator
        hdr = "clip_id,kind,generator"
        lines = [hdr] + [f"{r['clip_id']},{r['kind']},{r.get('generator','')}" for r in rows]
        (ep / "shotlist.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _file(self, ep, clip_id, kind="dialogue", size=1):
        """Layout the way assemble/animatic/qc do: title cards are episode-root."""
        if kind == "title card" or clip_id.endswith("-00"):
            p = ep / "title-card.mp4"
        else:
            p = ep / "clips" / f"{clip_id}.mp4"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)
        return p

    def test_write_refuses_gemini_claim_on_muse(self):
        with tempfile.TemporaryDirectory() as td:
            self._sandbox(td)
            with self.assertRaises(ValueError):
                gd.write_clip_meta("S1E1", "E1-01", "muse-video",
                                   note="this is Gemini output")

    def test_write_refuses_gemini_token_in_muse_note(self):
        with tempfile.TemporaryDirectory() as td:
            self._sandbox(td)
            with self.assertRaises(ValueError):
                gd.write_clip_meta("S1E1", "E1-01", "kling", note="Veo-quality render")

    def test_write_allows_gemini_provider_and_muse_honest_label(self):
        with tempfile.TemporaryDirectory() as td:
            ep = self._sandbox(td)
            (ep / "clips").mkdir(exist_ok=True)
            self._file(ep, "E1-01", size=10)
            p = gd.write_clip_meta("S1E1", "E1-01", "gemini-video", note="pilot")
            meta = json.loads(p.read_text(encoding="utf-8"))
            self.assertTrue(meta["claims_gemini"])
            self.assertEqual(meta["provider_id"], "gemini-video")
            self.assertEqual(meta["bytes"], 10)
            p2 = gd.write_clip_meta("S1E1", "E1-02", "muse-video", note="Muse Video pilot v3")
            self.assertFalse(json.loads(p2.read_text(encoding="utf-8"))["claims_gemini"])

    def test_check_passes_when_labels_agree(self):
        with tempfile.TemporaryDirectory() as td:
            ep = self._sandbox(td)
            self._shotlist(ep, [
                {"clip_id": "E1-00", "kind": "title card", "generator": "ffmpeg local (no inference)"},
                {"clip_id": "E1-01", "kind": "dialogue",
                 "generator": 'Google Gemini video (Omni, "Neon")'},
            ])
            self._file(ep, "E1-00", kind="title card")
            self._file(ep, "E1-01")
            gd.write_clip_meta("S1E1", "E1-00", "ffmpeg-local")
            gd.write_clip_meta("S1E1", "E1-01", "gemini-video")
            self.assertEqual(gd.check_labels("S1E1"), [])

    def test_check_flags_unlabeled_present_clip(self):
        with tempfile.TemporaryDirectory() as td:
            ep = self._sandbox(td)
            self._shotlist(ep, [{"clip_id": "E1-01", "kind": "dialogue", "generator": ""}])
            self._file(ep, "E1-01")
            issues = gd.check_labels("S1E1")
            self.assertEqual([i["code"] for i in issues], ["UNLABELED"])

    def test_check_flags_shotlist_gemini_claim_on_muse_clip(self):
        with tempfile.TemporaryDirectory() as td:
            ep = self._sandbox(td)
            self._shotlist(ep, [{"clip_id": "E1-01", "kind": "dialogue",
                                 "generator": "Google Gemini video (Omni)"}])
            self._file(ep, "E1-01")
            # honest Muse sidecar, dishonest shotlist cell
            gd.write_clip_meta("S1E1", "E1-01", "muse-video", note="Muse Video pilot")
            issues = gd.check_labels("S1E1")
            codes = {i["code"] for i in issues}
            self.assertIn("MISLABEL", codes)
            self.assertIn("DISAGREE", codes)

    def test_check_flags_stale_meta(self):
        with tempfile.TemporaryDirectory() as td:
            ep = self._sandbox(td)
            self._shotlist(ep, [{"clip_id": "E1-01", "kind": "dialogue", "generator": ""}])
            gd.write_clip_meta("S1E1", "E1-01", "gemini-video")
            issues = gd.check_labels("S1E1")
            self.assertEqual([i["code"] for i in issues], ["STALE_META"])

    def test_backfill_does_not_invent_provider(self):
        with tempfile.TemporaryDirectory() as td:
            ep = self._sandbox(td)
            self._shotlist(ep, [
                {"clip_id": "E1-00", "kind": "title card", "generator": "ffmpeg local (no inference)"},
                {"clip_id": "E1-01", "kind": "dialogue", "generator": ""},
                {"clip_id": "E1-02", "kind": "dialogue",
                 "generator": "Google Gemini video (Omni)"},
            ])
            self._file(ep, "E1-00", kind="title card")
            self._file(ep, "E1-01")
            self._file(ep, "E1-02")
            written = gd.backfill("S1E1", verbose=False)
            self.assertEqual(sorted(written), ["S1E1/E1-00", "S1E1/E1-02"])
            self.assertIsNone(gd.read_clip_meta("S1E1", "E1-01"))
            self.assertEqual(gd.read_clip_meta("S1E1", "E1-02")["provider_id"],
                             "gemini-video")

    def test_title_card_as_inference_provider_is_disagree(self):
        with tempfile.TemporaryDirectory() as td:
            ep = self._sandbox(td)
            self._shotlist(ep, [{"clip_id": "E1-00", "kind": "title card",
                                 "generator": "ffmpeg local (no inference)"}])
            self._file(ep, "E1-00", kind="title card")
            gd.write_clip_meta("S1E1", "E1-00", "gemini-video")
            issues = gd.check_labels("S1E1")
            self.assertTrue(any(i["code"] == "DISAGREE" for i in issues))


class DriverTests(unittest.TestCase):
    def _sandbox(self, td):
        root = pathlib.Path(td)
        ep = root / "production" / "S1E1"
        (ep / "clips").mkdir(parents=True)
        for fn in (gd.shotlist_path, gd.clips_dir, gd.meta_dir, gd.meta_path,
                   gd.clip_file, gd.read_clip_meta, gd.write_clip_meta,
                   gd.check_labels, gd.backfill, gd.load_shotlist,
                   gd.generate_missing, gd.inventory):
            fn.__globals__["EPS_ROOT"] = root / "production"
        saved_root = gd.write_clip_meta.__globals__["REPO_ROOT"]
        gd.write_clip_meta.__globals__["REPO_ROOT"] = root
        self.addCleanup(lambda: (
            gd.write_clip_meta.__globals__.update({"REPO_ROOT": saved_root}),
            [fn.__globals__.update({"EPS_ROOT": saved_root / "production"})
             for fn in (gd.shotlist_path, gd.clips_dir, gd.meta_dir, gd.meta_path,
                        gd.clip_file, gd.read_clip_meta, gd.write_clip_meta,
                        gd.check_labels, gd.backfill, gd.load_shotlist,
                        gd.generate_missing, gd.inventory)],
        ))
        return ep

    def test_gemini_driver_is_registered(self):
        d = gd.get_driver("gemini-video")
        self.assertEqual(d.provider_id, "gemini-video")

    def test_labelled_but_driverless_provider_still_resolves_for_check(self):
        # kling is in PROVIDERS (so labels can be audited) but has no driver yet;
        # get_driver must refuse generation rather than silently no-op.
        self.assertIn("kling", gd.PROVIDERS)
        with self.assertRaises(SystemExit):
            gd.get_driver("kling")

    def test_unknown_provider_driver_is_hard_stop(self):
        with self.assertRaises(SystemExit):
            gd.get_driver("sora-9000")

    def test_generate_missing_skips_present_and_title_cards(self):
        with tempfile.TemporaryDirectory() as td:
            ep = self._sandbox(td)
            (ep / "shotlist.csv").write_text(
                "clip_id,kind,generator\n"
                "E1-00,title card,ffmpeg local (no inference)\n"
                "E1-01,dialogue,\n"
                "E1-02,dialogue,\n", encoding="utf-8")
            (ep / "title-card.mp4").write_bytes(b"x")
            (ep / "clips" / "E1-01.mp4").write_bytes(b"x")
            called = []

            class FakeDriver:
                provider_id = "gemini-video"

                def generate(self, clip_id, episode):
                    called.append(clip_id)
                    p = ep / "clips" / f"{clip_id}.mp4"
                    p.write_bytes(b"y")
                    return p

            orig = gd.generate_missing.__globals__["get_driver"]
            gd.generate_missing.__globals__["get_driver"] = lambda pid=None: FakeDriver()
            self.addCleanup(lambda: gd.generate_missing.__globals__.update({"get_driver": orig}))
            ok, failed = gd.generate_missing("S1E1")
            self.assertEqual(ok, ["E1-02"])
            self.assertEqual(failed, [])
            self.assertEqual(called, ["E1-02"])


if __name__ == "__main__":
    unittest.main()
