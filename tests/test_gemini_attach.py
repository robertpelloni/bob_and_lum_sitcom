"""Contract tests for the upload-surface attach ladder (gemini_generate.py).

Why these exist: `materialize_upload_inputs` is the harness's most fragile
logic — a 3-attempt ladder (menu row -> submenu row -> Escape-and-retry) with
seen-label exclusion so the sidebar's "Files" link can never be re-clicked.
Before this extraction it was inline and only verifiable LIVE against Edge CDP,
which is the most expensive way to debug control flow (each live attempt burns
a Gemini chat). These tests pin the orchestration against a fake CDP page; the
embedded JS selectors remain the live-validated-only surface.

Covers the real 2026-12-08 failure shapes: label rename mid-flow ("Files" ->
"More uploads" submenu), inputs that materialize without a click, and the
give-up path that must raise a message naming what was tried.
"""
import asyncio
import json
import pathlib
import re
import runpy
import types
import unittest

GG_PATH = pathlib.Path(__file__).resolve().parent.parent / "production" / "gemini_generate.py"
gg = types.SimpleNamespace(**runpy.run_path(str(GG_PATH)))


class FakePG:
    """Scriptable stand-in for the Page CDP wrapper.

    js() tells the ladder's two snippets apart by signature ('const seen' =
    find_fresh_upload_row, 'data-pre' = mark_and_open_menu) and serves
    scripted results in call order. cmd() records Input events and serves
    scripted DOM.querySelectorAll node lists in call order.
    """

    def __init__(self, menu_results=("menu opened",), find_results=(), input_nodes=(),
                 composer_lens=()):
        self.menu_results = list(menu_results)
        self.find_results = list(find_results)   # each: None or label str
        self.input_nodes = list(input_nodes)     # each: list of node ids
        self.find_calls = []                     # embedded seen-labels per call
        self.mouse_events = []
        self.key_events = []
        self.composer_lens = list(composer_lens)  # scripted composer lengths (send verification)

    async def js(self, expr, await_promise=False):
        if "const seen" in expr:
            m = re.search(r"const seen = (\[[^\]]*\]);", expr)
            self.find_calls.append(json.loads(m.group(1)) if m else None)
            hit = self.find_results.pop(0) if self.find_results else None
            return None if hit is None else json.dumps(
                {"x": 10.0, "y": 20.0, "label": hit})
        if "data-pre" in expr:
            return self.menu_results.pop(0) if self.menu_results else "menu opened"
        if "composer_len" in expr:
            n = self.composer_lens.pop(0) if self.composer_lens else 0
            return json.dumps({"composer_len": n})
        raise AssertionError(f"unexpected js expression: {expr[:80]}")

    async def cmd(self, method, params=None):
        params = params or {}
        if method == "Input.dispatchMouseEvent":
            self.mouse_events.append(params["type"])
            return {"result": {}}
        if method == "Input.dispatchKeyEvent":
            self.key_events.append(params["type"])
            return {"result": {}}
        if method == "DOM.getDocument":
            return {"result": {"root": {"nodeId": 1}}}
        if method == "DOM.querySelectorAll":
            nodes = self.input_nodes.pop(0) if self.input_nodes else []
            return {"result": {"nodeIds": nodes}}
        raise AssertionError(f"unexpected cmd: {method}")


async def _no_sleep(_):
    pass


def run_ladder(pg):
    return asyncio.run(gg.materialize_upload_inputs(pg, sleep=_no_sleep))


class AttachLadderTests(unittest.TestCase):
    def test_click_materializes_inputs_first_attempt(self):
        pg = FakePG(find_results=["Files"], input_nodes=[[151]])
        self.assertEqual(run_ladder(pg), [151])
        self.assertEqual(pg.mouse_events,
                         ["mouseMoved", "mousePressed", "mouseReleased"])
        self.assertEqual(pg.find_calls, [[]])   # nothing seen yet

    def test_submenu_row_wins_second_attempt(self):
        # Real shape from 2026-12-08: first click ("Files") opens a submenu
        # instead of materializing inputs; the submenu row ("More uploads")
        # must win attempt 1 with the first label excluded.
        pg = FakePG(find_results=["Files", "More uploads"],
                    input_nodes=[[], [151]])
        self.assertEqual(run_ladder(pg), [151])
        self.assertEqual(pg.find_calls, [[], ["Files"]])
        self.assertEqual(len(pg.mouse_events), 6)  # one full click per attempt

    def test_inputs_without_click_short_circuits(self):
        # The menu may materialize inputs on its own; a null find must NOT
        # waste clicks — it checks the DOM and returns.
        pg = FakePG(find_results=[None], input_nodes=[[77]])
        self.assertEqual(run_ladder(pg), [77])
        self.assertEqual(pg.mouse_events, [])

    def test_gives_up_after_three_attempts_with_named_error(self):
        pg = FakePG(find_results=[None, None, None], input_nodes=[[], [], []])
        with self.assertRaises(RuntimeError) as ctx:
            run_ladder(pg)
        self.assertIn("no input[type=file] materialized", str(ctx.exception))
        self.assertEqual(pg.mouse_events, [])
        # attempt 2 is the hard reset: exactly one Escape down/up
        self.assertEqual(pg.key_events, ["keyDown", "keyUp"])

    def test_seen_labels_reset_on_attempt_two(self):
        # After the Escape reset the ladder may retry the ORIGINAL label —
        # the exclusion list must be back to empty for attempt 2.
        pg = FakePG(find_results=["Files", None, "Files"],
                    input_nodes=[[], [], [151]])
        self.assertEqual(run_ladder(pg), [151])
        self.assertEqual(pg.find_calls, [[], ["Files"], []])

    def test_menu_failure_raises_actionable_error(self):
        pg = FakePG(menu_results=("no tools button",))
        with self.assertRaises(RuntimeError) as ctx:
            run_ladder(pg)
        self.assertIn("no tools button", str(ctx.exception))


class SendVerificationTests(unittest.TestCase):
    """verify_send_took: the composer must drain after a real send.

    Regression pin for the 2026-12-08 E1-11 pilot: the send click hit a
    disabled button on the signed-out session, the prompt stayed in the
    composer, and the harness polled 420s for a video that could not exist.
    """

    def run_verify(self, pg):
        return asyncio.run(gg.verify_send_took(pg, sleep=_no_sleep))

    def test_composer_drains_first_check(self):
        pg = FakePG(composer_lens=[0])
        self.assertTrue(self.run_verify(pg))

    def test_composer_drains_after_retry(self):
        pg = FakePG(composer_lens=[42, 42, 0])
        self.assertTrue(self.run_verify(pg))

    def test_composer_never_drains_means_send_was_a_noop(self):
        pg = FakePG(composer_lens=[42] * 6)
        self.assertFalse(self.run_verify(pg))

    def test_missing_composer_node_counts_as_sent(self):
        # the composer can unmount after submit — absence is accepted
        pg = FakePG(composer_lens=[-1])
        self.assertTrue(self.run_verify(pg))


if __name__ == "__main__":
    unittest.main()
