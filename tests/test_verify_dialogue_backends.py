"""Contract tests for verify_dialogue.py's backend ladder and gate exit codes.

Why: `find_backend()` decides HOW the gate hears every clip — a silent
selection misfire means clips pass/fail on wrong evidence, which is the worst
possible failure for a dialogue gate. The ladder (faster-whisper -> whisper
CLI -> whisper.cpp -> nothing) plus `load_dialogue`'s shotlist filtering and
`main()`'s exit codes (run_episode's GATE stage keys off them) are pinned here
with fakes injected through `fn.__globals__` — the repo's established convention
for runpy-loaded modules (patch the function's real globals, not the returned
namespace copy; each test restores what it patched).
"""
import pathlib
import runpy
import sys
import tempfile
import types
import unittest

GG_PATH = pathlib.Path(__file__).resolve().parent.parent / "production" / "verify_dialogue.py"
vd = types.SimpleNamespace(**runpy.run_path(str(GG_PATH)))
# The functions' REAL globals (runpy returns a copy — see HANDOFF lesson).
GLOBALS = vd.find_backend.__globals__


class FakeModule:
    """stands in for the faster_whisper module"""

    def __init__(self):
        self.constructed = 0
        outer = self

        class WhisperModel:
            def __init__(self, *a, **kw):
                outer.constructed += 1

            def transcribe(self, path):
                seg = types.SimpleNamespace(text="hello bob")
                return [seg], None

        self.WhisperModel = WhisperModel


class FakeImportlib:
    def __init__(self, module=None, raises=False):
        self.module, self.raises = module, raises

    def import_module(self, name):
        if self.raises:
            raise ImportError("no faster-whisper on this interpreter")
        return self.module


class FakeShutil:
    def __init__(self, which_map=None):
        self.which_map = which_map or {}

    def which(self, name):
        return self.which_map.get(name)


class FakeSubprocess:
    """run() that either writes the transcript file whisper would produce."""

    def __init__(self, write_text=None):
        self.write_text = write_text
        self.calls = []

    def run(self, argv, **kw):
        self.calls.append(argv)
        if self.write_text is not None:
            # both backends write <clip>.txt next to the input
            out = pathlib.Path(argv[1] if "whisper-cli" not in argv[0] else argv[-1])
            target = out.with_suffix(".txt")
            if not target.suffix == ".txt":
                target = pathlib.Path(str(out) + ".txt")
            target.write_text(self.write_text, encoding="utf-8")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")


class GlobalsPatchTestCase(unittest.TestCase):
    """Base class: patch the functions' real globals and restore after each
    test (addCleanup keeps one test's fakes from leaking into the next)."""

    def patch_globals(self, **kw):
        saved = {k: GLOBALS.get(k) for k in kw}
        GLOBALS.update(kw)
        self.addCleanup(lambda: [GLOBALS.update({k: v}) for k, v in saved.items()])


class BackendLadderTests(GlobalsPatchTestCase):
    def test_faster_whisper_preferred_and_model_is_lazy(self):
        mod = FakeModule()
        self.patch_globals(importlib=FakeImportlib(module=mod),
                           shutil=FakeShutil())
        name, run = vd.find_backend()
        self.assertEqual(name, "faster-whisper")
        self.assertEqual(mod.constructed, 0, "model must not load at probe time")
        self.assertEqual(run(pathlib.Path("x.mp4")), "hello bob")
        self.assertEqual(mod.constructed, 1)
        run(pathlib.Path("y.mp4"))
        self.assertEqual(mod.constructed, 1, "model must be reused across clips")

    def test_whisper_cli_fallback_transcribes_and_cleans_up(self):
        self.patch_globals(importlib=FakeImportlib(raises=True),
                           shutil=FakeShutil({"whisper": "/usr/bin/whisper"}),
                           subprocess=FakeSubprocess(write_text="hi there"))
        name, run = vd.find_backend()
        self.assertEqual(name, "whisper-cli")
        with tempfile.TemporaryDirectory() as td:
            mp4 = pathlib.Path(td) / "clip.mp4"
            mp4.write_bytes(b"x")
            self.assertEqual(run(mp4), "hi there")
            self.assertFalse(mp4.with_suffix(".txt").exists(),
                             "transcript scratch file must be cleaned up")

    def test_whisper_cli_failure_returns_empty_not_garbage(self):
        self.patch_globals(importlib=FakeImportlib(raises=True),
                           shutil=FakeShutil({"whisper": "/usr/bin/whisper"}),
                           subprocess=FakeSubprocess(write_text=None))
        name, run = vd.find_backend()
        with tempfile.TemporaryDirectory() as td:
            mp4 = pathlib.Path(td) / "clip.mp4"
            mp4.write_bytes(b"x")
            self.assertEqual(run(mp4), "", "failed transcription -> empty (score 0, safe fail)")
            self.assertEqual(list(pathlib.Path(td).glob("*.txt")), [], "no leftovers")

    def test_whisper_cpp_fallback_uses_whisper_cli_binary(self):
        self.patch_globals(importlib=FakeImportlib(raises=True),
                           shutil=FakeShutil({"whisper-cli": "/opt/cpp/whisper-cli",
                                              "main": "/opt/cpp/main"}),
                           subprocess=FakeSubprocess(write_text="cpp words"))
        name, run = vd.find_backend()
        self.assertEqual(name, "whisper.cpp")
        with tempfile.TemporaryDirectory() as td:
            mp4 = pathlib.Path(td) / "clip.mp4"
            mp4.write_bytes(b"x")
            self.assertEqual(run(mp4), "cpp words")
            # the binary actually invoked must be whisper-cli, never a stray `main`
            self.assertEqual(GLOBALS["subprocess"].calls[0][0], "/opt/cpp/whisper-cli")

    def test_nothing_available_returns_none_pair(self):
        self.patch_globals(importlib=FakeImportlib(raises=True), shutil=FakeShutil())
        self.assertEqual(vd.find_backend(), (None, None))


class LoadDialogueTests(unittest.TestCase):
    def _shotlist(self, td, body):
        ep = pathlib.Path(td) / "production" / "S1E1"
        ep.mkdir(parents=True)
        (ep / "shotlist.csv").write_text(body, encoding="utf-8")
        return pathlib.Path(td)

    def test_title_cards_empty_dialogue_and_clip_filter(self):
        body = ("clip_id,kind,dialogue\n"
                "E1-01,dialogue,hello bob\n"
                "E1-02,title card,\n"
                "E1-03,dialogue,\n"
                "E1-04,dialogue,good news\n")
        with tempfile.TemporaryDirectory() as td:
            saved = GLOBALS.get("REPO_ROOT")
            GLOBALS["REPO_ROOT"] = self._shotlist(td, body)
            self.addCleanup(lambda: GLOBALS.update({"REPO_ROOT": saved}))
            self.assertEqual(vd.load_dialogue("S1E1"),
                             [("E1-01", "hello bob"), ("E1-04", "good news")])
            self.assertEqual(vd.load_dialogue("S1E1", "E1-04"), [("E1-04", "good news")])

    def test_dropped_trailing_columns_do_not_crash(self):
        # real shotlists drop trailing empties; zip(strict=False) must cope
        body = "clip_id,kind,dialogue,notes\nE1-01,dialogue,hi\n"
        with tempfile.TemporaryDirectory() as td:
            saved = GLOBALS.get("REPO_ROOT")
            GLOBALS["REPO_ROOT"] = self._shotlist(td, body)
            self.addCleanup(lambda: GLOBALS.update({"REPO_ROOT": saved}))
            self.assertEqual(vd.load_dialogue("S1E1"), [("E1-01", "hi")])

    def test_missing_shotlist_is_a_hard_stop(self):
        with tempfile.TemporaryDirectory() as td:
            saved = GLOBALS.get("REPO_ROOT")
            GLOBALS["REPO_ROOT"] = pathlib.Path(td)
            self.addCleanup(lambda: GLOBALS.update({"REPO_ROOT": saved}))
            with self.assertRaises(SystemExit):
                vd.load_dialogue("S1E1")


class GateExitCodeTests(GlobalsPatchTestCase):
    """run_episode's GATE stage reads these exit codes — pin the contract."""

    def _run_main(self, argv, backend, transcribe, dialogue, repo):
        self.patch_globals(find_backend=lambda: (backend, transcribe),
                           load_dialogue=lambda ep, c=None: dialogue,
                           REPO_ROOT=repo)
        old = sys.argv
        sys.argv = ["verify_dialogue.py"] + argv
        self.addCleanup(lambda: setattr(sys, "argv", old))
        try:
            vd.main()
        except SystemExit as e:
            return e.code
        return 0

    def test_no_backend_exits_2(self):
        code = self._run_main([], None, None, [], pathlib.Path("."))
        self.assertEqual(code, 2)

    def test_no_dialogue_bearing_clips_exits_0(self):
        code = self._run_main([], "fake", lambda p: "", [], pathlib.Path("."))
        self.assertEqual(code, 0)

    def test_passing_clip_exits_0_failing_clip_exits_1(self):
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)
            clips = repo / "production" / "S1E1" / "clips"
            clips.mkdir(parents=True)
            (clips / "E1-01.mp4").write_bytes(b"x")
            good = self._run_main([], "fake", lambda p: "hello bob exactly",
                                  [("E1-01", "hello bob exactly")], repo)
            self.assertEqual(good, 0)
            bad = self._run_main([], "fake", lambda p: "utterly wrong words",
                                 [("E1-01", "hello bob exactly")], repo)
            self.assertEqual(bad, 1)


if __name__ == "__main__":
    unittest.main()
