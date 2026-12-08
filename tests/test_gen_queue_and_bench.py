"""Contract tests for gen_queue.py and bench_whisper.py.

Why: gen_queue's inventory is the number the whole team acts on ("how many
clips are left"), and a miscount (e.g. treating a zero-byte truncated download
as present) would poison assembly later. bench_whisper's WER is the number that
decides model choice — its edit-distance math must be right or every recorded
number is wrong. Both are pure logic and pinned here with temp dirs and a fake
transcriber; no models, no browser, no network.
"""
import pathlib
import runpy
import tempfile
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
gq = types.SimpleNamespace(**runpy.run_path(str(ROOT / "production" / "gen_queue.py")))
bw = types.SimpleNamespace(**runpy.run_path(str(ROOT / "production" / "bench_whisper.py")))


class GenQueueInventoryTests(unittest.TestCase):
    def _episode(self, td, rows, sizes):
        """rows: [(clip_id, kind)], sizes: {clip_id: bytes}"""
        ep = pathlib.Path(td) / "production" / "S1E1"
        (ep / "clips").mkdir(parents=True)
        (ep / "shotlist.csv").write_text(
            "clip_id,kind,dialogue\n" + "\n".join(f"{c},{k},line {c}" for c, k in rows),
            encoding="utf-8")
        for cid, size in sizes.items():
            (ep / "clips" / f"{cid}.mp4").write_bytes(b"x" * size)
        return pathlib.Path(td)

    def _with_root(self, td):
        saved = gq.inventory.__globals__["REPO_ROOT"]
        gq.inventory.__globals__["REPO_ROOT"] = pathlib.Path(td)
        self.addCleanup(lambda: gq.inventory.__globals__.update({"REPO_ROOT": saved}))

    def test_present_missing_and_title_cards_are_classified(self):
        rows = [("E1-00", "title card"), ("E1-01", "dialogue"),
                ("E1-02", "dialogue"), ("E1-03", "dialogue")]
        with tempfile.TemporaryDirectory() as td:
            self._with_root(self._episode(td, rows,
                                          {"E1-01": 1234, "E1-02": 99}))
            inv = gq.inventory("S1E1")
        self.assertEqual(inv["title_cards"], ["E1-00"])
        self.assertEqual([c for c, _ in inv["present"]], ["E1-01", "E1-02"])
        self.assertEqual(inv["missing"], ["E1-03"])
        self.assertEqual(dict(inv["present"])["E1-01"], 1234)

    def test_zero_byte_clip_counts_as_missing(self):
        # A truncated download must never read as present — it would pass the
        # queue and then poison assembly/QC downstream.
        rows = [("E1-01", "dialogue")]
        with tempfile.TemporaryDirectory() as td:
            self._with_root(self._episode(td, rows, {"E1-01": 0}))
            inv = gq.inventory("S1E1")
        self.assertEqual(inv["missing"], ["E1-01"])
        self.assertEqual(inv["present"], [])

    def test_missing_shotlist_is_a_hard_stop(self):
        with tempfile.TemporaryDirectory() as td:
            self._with_root(td)
            with self.assertRaises(SystemExit):
                gq.inventory("S1E1")


class WerMathTests(unittest.TestCase):
    def test_exact_match_is_zero(self):
        self.assertEqual(bw.wer("alpha bravo charlie", "alpha bravo charlie"), 0.0)

    def test_all_wrong_is_one_or_more_capped_at_one(self):
        self.assertGreaterEqual(bw.wer("alpha bravo charlie", "x y z w v u"), 1.0)

    def test_single_substitution_in_three(self):
        # "alpha bravo charlie" -> "alpha bravo zulu" = 1 error / 3 tokens
        self.assertAlmostEqual(bw.wer("alpha bravo charlie", "alpha bravo zulu"), 1 / 3, places=4)

    def test_deletion_and_insertion_count(self):
        self.assertAlmostEqual(bw.wer("alpha bravo charlie", "alpha charlie"), 1 / 3, places=4)
        self.assertAlmostEqual(bw.wer("alpha bravo", "alpha bravo charlie delta"), 1.0, places=4)

    def test_empty_reference_is_zero_empty_hypothesis_is_one(self):
        self.assertEqual(bw.wer("", "anything at all"), 0.0)
        self.assertEqual(bw.wer("words here", ""), 1.0)

    def test_normalization_applies_before_compare(self):
        # stage directions + punctuation + case must not count as errors —
        # this is the gate's own normalizer, so the bench measures what the
        # PASS/FAIL decision sees.
        self.assertEqual(bw.wer("Hello, Bob! (beat)", "hello bob"), 0.0)


class BenchAggregationTests(unittest.TestCase):
    def test_corpus_wer_pools_errors_not_mean_of_clips(self):
        # short line fully wrong (1 error / 2 tokens) + long line perfect:
        # corpus = 1/12, NOT the mean (0.5 + 0.0) / 2 = 0.25
        items = [("E1-01", "hi bob", "a.mp4"),
                 ("E1-02", "alpha bravo charlie delta echo foxtrot golf hotel india juliet", "b.mp4")]
        result = bw.run_bench(lambda p: "totally wrong" if p == "a.mp4" else items[1][1],
                              items)
        self.assertEqual(result["corpus_errors"], 2)  # "hi bob" -> 2 token errors
        self.assertEqual(result["corpus_tokens"], 12)
        self.assertAlmostEqual(result["corpus_wer"], 2 / 12, places=6)
        self.assertEqual([c for c, _, _ in result["per_clip"]], ["E1-01", "E1-02"])


if __name__ == "__main__":
    unittest.main()
