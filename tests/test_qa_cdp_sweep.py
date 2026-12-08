"""Contract tests for qa_cdp_sweep.py's telemetry classifier + Page event capture.

Why: the classifier decides what the audit reports as FAIL vs WARN — a bucket
mis-sort would either bury a real console error or cry wolf on protocol noise.
And Page.events is the capture mechanism everything else depends on: events
used to be DROPPED by the reader, so the audit would have run blind. Both are
pure logic, pinned here with no browser.
"""
import asyncio
import json
import pathlib
import runpy
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
gg = types.SimpleNamespace(**runpy.run_path(str(ROOT / "production" / "gemini_generate.py")))
qs = types.SimpleNamespace(**runpy.run_path(str(ROOT / "production" / "qa_cdp_sweep.py")))


class FakeWS:
    """Queue-backed so the test controls exactly when each message arrives —
    the reader starts at construction, so a plain list would race the cmds."""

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


class EventCaptureTests(unittest.TestCase):
    """Page.events: the reader must keep events instead of dropping them,
    while responses still resolve their pending futures exactly once."""

    def test_events_are_captured_and_responses_resolve_futures(self):
        async def scenario():
            ws = FakeWS()
            pg = gg.Page(ws, "t1")
            t = asyncio.ensure_future(pg.cmd("One"))
            await asyncio.sleep(0)  # cmd registers + sends
            ws.put({"id": ws.sent[0]["id"], "result": {"ok": 1}})   # -> future
            ws.put({"method": "Page.fileChooserOpened", "params": {}})  # -> events
            res = await t
            await asyncio.sleep(0.05)
            return [m.get("method") for m in pg.events], res.get("result")

        methods, result = asyncio.run(scenario())
        self.assertEqual(methods, ["Page.fileChooserOpened"])
        self.assertEqual(result, {"ok": 1})

    def test_unmatched_responses_are_kept_for_the_noise_bucket(self):
        async def scenario():
            ws = FakeWS()
            pg = gg.Page(ws, "t1")
            ws.put({"id": 99, "result": {}})  # id we never issued
            ws.put(ConnectionResetError("done"))
            await asyncio.sleep(0.05)
            return list(pg.events)

        self.assertEqual(asyncio.run(scenario()), [{"id": 99, "result": {}}])

    def test_event_capture_is_bounded(self):
        async def scenario():
            ws = FakeWS()
            pg = gg.Page(ws, "t1")
            for i in range(600):
                ws.put({"method": "Ping", "params": {"n": i}})
            ws.put(ConnectionResetError("done"))
            await asyncio.sleep(0.3)
            return len(pg.events)

        # 500-cap: a long batch must not leak memory
        self.assertEqual(asyncio.run(scenario()), 500)


class ClassifyEventsTests(unittest.TestCase):
    def test_console_buckets_by_severity(self):
        ev = [
            {"method": "Runtime.consoleAPICalled", "params": {"type": "error",
             "args": [{"value": "boom"}]}},
            {"method": "Runtime.consoleAPICalled", "params": {"type": "log",
             "args": [{"value": "chatter"}]}},                      # must NOT count
            {"method": "Runtime.exceptionThrown", "params": {"exceptionDetails":
             {"text": "TypeError", "url": "http://x/app.js", "lineNumber": 7}}},
        ]
        out = qs.classify_events(ev)
        self.assertEqual(len(out["console"]), 2)
        self.assertIn("console.error: boom", out["console"][0])
        self.assertIn("uncaught: TypeError", out["console"][1])
        self.assertIn(":7", out["console"][1])

    def test_network_buckets_failures_and_4xx(self):
        ev = [
            {"method": "Network.loadingFailed", "params": {"errorText": "net::ERR_ABORTED",
             "type": "Fetch"}},
            {"method": "Network.responseReceived", "params": {"response":
             {"status": 500, "url": "http://x/api/y"}}},
            {"method": "Network.responseReceived", "params": {"response":
             {"status": 200, "url": "http://x/ok"}}},               # must NOT count
            {"method": "Log.entryAdded", "params": {"entry": {"level": "error",
             "text": "CSP blocked"}}},
        ]
        out = qs.classify_events(ev)
        self.assertEqual(len(out["network"]), 3)
        self.assertIn("request failed", out["network"][0])
        self.assertIn("HTTP 500", out["network"][1])
        self.assertIn("CSP blocked", out["network"][2])

    def test_unmatched_responses_are_protocol_noise_not_failures(self):
        out = qs.classify_events([{"id": 99, "result": {}}])
        self.assertEqual(out["console"], [])
        self.assertEqual(out["network"], [])
        self.assertEqual(out["page"], ["unmatched response id=99"])

    def test_clean_run_reports_nothing(self):
        out = qs.classify_events([{"method": "Page.loadEventFired", "params": {}}])
        self.assertEqual(out, {"console": [], "network": [], "page": []})


if __name__ == "__main__":
    unittest.main()
