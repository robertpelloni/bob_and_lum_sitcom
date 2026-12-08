"""Tests for production/gemini_generate.py episode routing (no browser needed).

These exist because the v1.8.2 "episode-generic" parameterization silently
no-op'd (replacements targeted function names that didn't exist in the file
and nothing asserted they matched), and the CHANGELOG claimed the work landed.
These tests pin the contract: clip IDs and paths must derive from the episode,
never from a hardcoded "S1E1"/"E1-" constant.
"""
import importlib.util
import pathlib
import unittest

_GG_PATH = pathlib.Path(__file__).resolve().parent.parent / "production" / "gemini_generate.py"
def _load():
    # Function scope so the raise-guard narrows a LOCAL: module-level narrowing
    # after a guard is where analyzers disagree, and we want zero ambiguity.
    spec = importlib.util.spec_from_file_location("gemini_generate", _GG_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load module from {_GG_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gg = _load()


class ShotlistRoutingTests(unittest.TestCase):
    def test_load_clip_reads_the_episode_named(self):
        row = gg.load_clip("E1-11", "S1E1")
        self.assertEqual(row["episode"], "S1E1")
        # prompt column carries the dialogue inline ("DIALOGUE (speak exactly)")
        self.assertIn("DIALOGUE", row["prompt"])

    def test_wrong_episode_rejects_a_real_clip(self):
        # E1-11 exists in S1E1 but must NOT resolve against S1E2's shotlist
        with self.assertRaises(SystemExit):
            gg.load_clip("E1-11", "S1E2")

    def test_clip_ids_are_taken_from_the_shotlist_not_hardcoded(self):
        # S1E2 clips are E2-xx: a hardcoded "E1-" prefix would break every
        # episode after the first, which is exactly the bug being pinned here.
        ids = gg.resolve_batch("S1E2", 1, 3)
        self.assertEqual(ids, ["E2-01", "E2-02", "E2-03"])

    def test_batch_excludes_title_cards(self):
        ids = gg.resolve_batch("S1E1", 0, 2)
        self.assertEqual(ids, ["E1-01", "E1-02"])  # E1-00 title card excluded

    def test_paths_derive_from_episode(self):
        self.assertEqual(gg.shotlist_path("S1E2"),
                         gg.EPISODES_DIR / "S1E2" / "shotlist.csv")
        self.assertEqual(gg.clips_dir("S1E2"),
                         gg.EPISODES_DIR / "S1E2" / "clips")


if __name__ == "__main__":
    unittest.main()
