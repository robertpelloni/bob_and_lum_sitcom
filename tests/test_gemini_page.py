"""Contract tests for the Page CDP wrapper (gemini_generate.py).

Why: `Page` is the harness's transport — every live action rides on its
request/response correlation and its background reader. Two failure modes are
expensive when they regress in production:
  1. Events arriving BETWEEN commands must not stall the reader (the original
     deadlock: Page.fileChooserOpened sat unread in the socket buffer).
  2. A dead connection must fail in-flight cmd() calls fast, not hang the
     batch — Edge crashing mid-generation is exactly when this matters.
Both are pinned here against a fake websocket; no browser required.
"""
import asyncio
import json
import pathlib
import runpy
import types
import unittest

GG_PATH = pathlib.Path(__file__).resolve().parent.parent / "production" / "gemini_generate.py"
gg = types.SimpleNamespace(**runpy.run_path(str(GG_PATH)))


class FakeWS:
    """Async queue-backed stand-in for a websockets connection.

    `put()` scripts what the "server" sends (dicts are JSON-encoded, exception
    instances are raised by recv — simulating a dropped connection).
    """

    def __init__(self):
        self.queue = asyncio.Queue()
        self.sent = []

    def put(self, item):
        self.queue.put_nowait(item)

    async def recv(self):
        item = await self.queue.get()
        if isinstance(item, Exception):
            raise item
        return json.dumps(item)

    async def send(self, data):
        self.sent.append(json.loads(data))


class PageWrapperTests(unittest.TestCase):
    def run_coro(self, coro):
        return asyncio.run(coro)

    def test_responses_correlate_by_id_out_of_order(self):
        async def scenario():
            ws = FakeWS()
            pg = gg.Page(ws, "tab1")
            t1 = asyncio.ensure_future(pg.cmd("One"))
            t2 = asyncio.ensure_future(pg.cmd("Two"))
            await asyncio.sleep(0)  # both register + send
            ids = [m["id"] for m in ws.sent]
            self.assertEqual(len(ids), 2)
            ws.put({"id": ids[1], "result": {"which": "two"}})
            ws.put({"id": ids[0], "result": {"which": "one"}})
            r2, r1 = await t2, await t1
            return r1["result"]["which"], r2["result"]["which"]

        self.assertEqual(self.run_coro(scenario()), ("one", "two"))

    def test_event_between_commands_does_not_deadlock(self):
        async def scenario():
            ws = FakeWS()
            pg = gg.Page(ws, "tab1")
            t = asyncio.ensure_future(pg.cmd("Runtime.enable"))
            await asyncio.sleep(0)
            mid = ws.sent[0]["id"]
            # An async event arrives BEFORE the response — the reader must
            # skip it and still resolve the command (regression pin for the
            # fileChooserOpened deadlock).
            ws.put({"method": "Page.fileChooserOpened", "params": {}})
            ws.put({"id": mid, "result": {"ok": True}})
            return await asyncio.wait_for(t, timeout=2)

        self.assertTrue(self.run_coro(scenario())["result"]["ok"])

    def test_js_unwraps_value_and_flags_promises(self):
        async def scenario():
            ws = FakeWS()
            pg = gg.Page(ws, "tab1")
            t = asyncio.ensure_future(pg.js("1+1", await_promise=True))
            await asyncio.sleep(0)
            ws.put({"id": ws.sent[0]["id"],
                    "result": {"result": {"value": 2}}})
            val = await t
            params = ws.sent[0]["params"]
            return val, params["awaitPromise"], params["returnByValue"]

        self.assertEqual(self.run_coro(scenario()), (2, True, True))

    def test_js_returns_none_on_unexpected_shape(self):
        async def scenario():
            ws = FakeWS()
            pg = gg.Page(ws, "tab1")
            t = asyncio.ensure_future(pg.js("boom"))
            await asyncio.sleep(0)
            ws.put({"id": ws.sent[0]["id"], "result": {"result": {}}})
            return await t

        self.assertIsNone(self.run_coro(scenario()))

    def test_connection_loss_fails_inflight_command_fast(self):
        async def scenario():
            ws = FakeWS()
            pg = gg.Page(ws, "tab1")
            t = asyncio.ensure_future(pg.cmd("Runtime.enable"))
            await asyncio.sleep(0)
            ws.put(ConnectionResetError("edge died"))
            with self.assertRaises(RuntimeError) as ctx:
                await asyncio.wait_for(t, timeout=2)
            return str(ctx.exception), dict(pg.pending)

        msg, pending = self.run_coro(scenario())
        self.assertIn("CDP connection lost", msg)
        self.assertEqual(pending, {})  # no orphan futures left behind

    def test_pending_map_is_clean_after_normal_completion(self):
        async def scenario():
            ws = FakeWS()
            pg = gg.Page(ws, "tab1")
            t = asyncio.ensure_future(pg.cmd("One"))
            await asyncio.sleep(0)
            ws.put({"id": ws.sent[0]["id"], "result": {}})
            await t
            return dict(pg.pending)

        self.assertEqual(self.run_coro(scenario()), {})


class PageDiagTests(unittest.TestCase):
    """page_diag flattens page state into one error line (failure forensics)."""

    def test_flattens_newlines_and_truncates(self):
        async def scenario():
            class StubPG:
                async def js(self, expr, await_promise=False):
                    return "line one\nline two\n" + "x" * 600
            return await gg.page_diag(StubPG(), tail=500)

        out = asyncio.run(scenario())
        self.assertNotIn("\n", out)
        self.assertIn("line one | line two", out)
        self.assertLessEqual(len(out), 400)

    def test_survives_empty_page(self):
        async def scenario():
            class StubPG:
                async def js(self, expr, await_promise=False):
                    return None
            return await gg.page_diag(StubPG())

        self.assertEqual(asyncio.run(scenario()), "")


if __name__ == "__main__":
    unittest.main()
