"""Tests for production/verify_dialogue.py scoring and matching (pure logic)."""
import pathlib
import runpy
import types
import unittest

# Loaded from an explicit file path (production/ is a script dir, not a
# package) via runpy — no importlib typing surface to dispute.
_VD_PATH = pathlib.Path(__file__).resolve().parent.parent / "production" / "verify_dialogue.py"
# runpy loads the script with zero importlib typing surface (no ModuleSpec,
# no Optional narrowing for any checker to disagree about). The returned dict
# becomes a SimpleNamespace so attribute access stays identical to a module.
# run_name "<run_path>" keeps the file's __main__ block from firing, same as
# the exec_module form it replaces.
vd = types.SimpleNamespace(**runpy.run_path(str(_VD_PATH)))


class NormalizeTests(unittest.TestCase):
    def test_stage_directions_are_stripped(self):
        # Speaker labels ("BOB:") are stripped with their colon: ASR has no
        # diarization and never emits them, so they can't count against recall.
        self.assertEqual(vd.normalize("[Camera stays wide] BOB: Morning!"),
                         "morning")

    def test_punctuation_and_case_collapse(self):
        # Apostrophes delete (so "lum's" == "lums"), other punctuation -> space
        self.assertEqual(vd.normalize("Lum's fine... really?  YES."),
                         "lums fine really yes")


class ScoreTests(unittest.TestCase):
    def test_exact_match_scores_one(self):
        self.assertEqual(vd.score("BOB: You want some coffee?", "BOB: You want some coffee?"), 1.0)

    def test_empty_heard_scores_zero(self):
        self.assertEqual(vd.score("BOB: Coffee?", "   "), 0.0)

    def test_partial_delivery_lands_between(self):
        s = vd.score("BOB: You want some coffee? It is not good coffee.",
                     "you want some coffee")
        self.assertGreater(s, 0.5)
        self.assertLess(s, 1.0)

    def test_wrong_line_scores_low(self):
        s = vd.score("BOB: You want some coffee?", "LUM: The moon is a nightlight.")
        self.assertLess(s, 0.4)

    def test_numerals_are_dropped_from_both_sides(self):
        # ASR writes "3 47" where the script says "three forty seven" —
        # numeral tokens vanish from BOTH sides so format can't distort the score.
        self.assertEqual(vd.normalize("its three forty seven"), "its")
        self.assertEqual(vd.score("BOB: Its three forty seven.", "its 3 47"), 1.0)

    def test_case_and_punctuation_do_not_matter(self):
        # Script with a speaker label against label-less ASR: both normalize to "morning"
        self.assertEqual(vd.score("BOB: Morning.", "morning"), 1.0)


class BackendProbeTests(unittest.TestCase):
    def test_find_backend_never_crashes(self):
        """Probing returns a (name, callable) pair or (None, None) — never raises."""
        name, fn = vd.find_backend()
        if name is None:
            self.assertIsNone(fn)
        else:
            self.assertTrue(callable(fn))


if __name__ == "__main__":
    unittest.main()
