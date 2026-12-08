"""Contract tests for production/run_episode.py's stage dispatcher.

These exist because the very first read of main() found that the "assemble"
stage had NO branch in the dispatch loop: the iteration fell through with the
previous stage's rc and printed "PIPELINE COMPLETE" without ever assembling —
the same silent-no-op class as the v1.8.2 parameterization incident. These
tests pin the contract: every stage in STAGES must reach its function, and the
exit-code semantics (0 done / 1 failed / 2 blocked) must survive the loop.

Patching note (learned the hard way — the first two drafts of this file ran
the REAL pipeline, including a full dialogue-gate transcription, because the
mocks went in through the wrong dict): runpy.run_path() returns a COPY of the
script's globals, so patching that copy reaches nothing. The only dict main()
reads is main.__globals__ — patch THAT.
"""
import pathlib
import runpy
import sys
import types
import unittest
from unittest import mock

RE_PATH = pathlib.Path(__file__).resolve().parent.parent / "production" / "run_episode.py"
re = types.SimpleNamespace(**runpy.run_path(str(RE_PATH)))
GLOB = re.main.__globals__  # the real namespace main() and generate() read


def fake_stage(calls, name, rc=0):
    def fn(*a, **kw):
        calls.append(name)
        return rc
    return fn


def fake_gg(shotlist_rows, clips_dir, kind_of):
    """A stand-in gemini_generate module (setattr: dynamic by design)."""
    m = types.ModuleType("gemini_generate")
    setattr(m, "shotlist_rows", shotlist_rows)
    setattr(m, "clips_dir", clips_dir)
    setattr(m, "load_clip", lambda cid, ep: {"kind": kind_of(cid)})
    return m


class StageDispatchTests(unittest.TestCase):
    """Every STAGES entry must actually dispatch — no fall-through holes."""

    def _run_main(self, argv, calls, rc=0):
        with mock.patch.object(sys, "argv", ["run_episode.py", *argv]), \
             mock.patch.dict(GLOB, {
                 "preflight": fake_stage(calls, "preflight", rc),
                 "generate": fake_stage(calls, "generate", rc),
                 "clip_qc": fake_stage(calls, "clip-qc", rc),
                 "gate": fake_stage(calls, "gate", rc),
                 "assemble_stage": fake_stage(calls, "assemble", rc),
             }):
            return re.main()

    def test_every_stage_dispatches_in_order(self):
        calls = []
        self.assertEqual(self._run_main(["--episode", "S1E1"], calls), 0)
        self.assertEqual(calls, re.STAGES)  # no stage may be silently skipped

    def test_assemble_is_not_a_fallthrough_noop(self):
        # The pinned bug: without a dispatch branch, the loop ran to
        # "PIPELINE COMPLETE" with assemble never called.
        calls = []
        self._run_main(["--episode", "S1E1", "--from-stage", "assemble"], calls)
        self.assertEqual(calls, ["assemble"])

    def test_from_stage_resumes_at_the_named_stage(self):
        calls = []
        self._run_main(["--episode", "S1E1", "--from-stage", "clip-qc"], calls)
        self.assertEqual(calls, ["clip-qc", "gate", "assemble"])

    def test_blocked_stage_returns_two(self):
        self.assertEqual(self._run_main(["--episode", "S1E1"], [], rc=2), 2)

    def test_failed_stage_returns_one(self):
        self.assertEqual(self._run_main(["--episode", "S1E1"], [], rc=1), 1)

    def test_skip_gate_drops_gate_but_still_assembles(self):
        calls = []
        self.assertEqual(self._run_main(["--episode", "S1E1", "--skip-gate"], calls), 0)
        self.assertEqual(calls, ["preflight", "generate", "clip-qc", "assemble"])


class StageContractTests(unittest.TestCase):
    def test_stages_are_the_documented_five(self):
        self.assertEqual(re.STAGES,
                         ["preflight", "generate", "clip-qc", "gate", "assemble"])

    def test_generate_only_touches_missing_clips(self):
        # Idempotence contract: existing clip files are never regenerated.
        # With every clip present, generate() must spawn nothing and return 0.
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fake_clips = pathlib.Path(td) / "clips"
            fake_clips.mkdir()
            for cid in ("E9-01", "E9-02"):
                (fake_clips / f"{cid}.mp4").write_bytes(b"x")
            gg = fake_gg(
                shotlist_rows=lambda ep: (["clip_id"],
                                          [["E9-01"], ["E9-02"], ["E9-00"]]),
                clips_dir=lambda ep: fake_clips,
                kind_of=lambda cid: "title card" if cid.endswith("-00") else "action")

            def must_not_run(*a, **kw):
                raise AssertionError(
                    "generate must not spawn anything when no clip is missing")

            with mock.patch.dict(sys.modules, {"gemini_generate": gg}), \
                 mock.patch.dict(GLOB, {"run": must_not_run}):
                self.assertEqual(re.generate("S9E9"), 0)

    def test_generate_reports_missing_clips(self):
        # Inverse contract: a hole in the clips dir means a generation is
        # attempted for exactly that clip.
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fake_clips = pathlib.Path(td) / "clips"
            fake_clips.mkdir()
            (fake_clips / "E9-01.mp4").write_bytes(b"x")
            spawned = []
            gg = fake_gg(
                shotlist_rows=lambda ep: (["clip_id"], [["E9-01"], ["E9-02"]]),
                clips_dir=lambda ep: fake_clips,
                kind_of=lambda cid: "action")

            def record(cmd, **kw):
                spawned.append([str(c) for c in cmd])
                return types.SimpleNamespace(returncode=0)

            with mock.patch.dict(sys.modules, {"gemini_generate": gg}), \
                 mock.patch.dict(GLOB, {"run": record}):
                self.assertEqual(re.generate("S9E9"), 0)
            self.assertEqual(len(spawned), 1)
            self.assertIn("E9-02", spawned[0])


if __name__ == "__main__":
    unittest.main()
