"""Contract tests for qa_routes.py — the route-manifest sweeper.

Why: the sweeper's whole value is the drift contract — it must FAIL when
dashboard.py grows a route nobody probes, and it must never call the kill
switch (/api/quit) against the service under test. Both properties are pinned
here against a test-booted ThreadingServer (the same class production runs),
per the repo convention that tests boot the production server class.
"""
import pathlib
import runpy
import threading
import types
import unittest
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
DASH = types.SimpleNamespace(**runpy.run_path(str(ROOT / "dashboard.py")))
QA = types.SimpleNamespace(**runpy.run_path(str(ROOT / "production" / "qa_routes.py")))


class RouteManifestTests(unittest.TestCase):
    def test_manifest_matches_known_routes_both_ways(self):
        """The drift contract itself: parser output == the probed set. If this
        fails, either dashboard.py grew a route (add a probe) or qa_routes.py's
        parser drifted (fix extract_manifest) — either way coverage is stale."""
        manifest = QA.extract_manifest((ROOT / "dashboard.py").read_text(encoding="utf-8"))
        self.assertEqual(manifest, {"GET": set(QA.KNOWN_ROUTES["GET"]),
                                    "POST": set(QA.KNOWN_ROUTES["POST"])})

    def test_uncovered_route_is_reported_as_drift(self):
        src = (ROOT / "dashboard.py").read_text(encoding="utf-8")
        # Simulate someone adding a route to the dispatch without a probe.
        src = src.replace('if path == "/api/status":',
                          'if path == "/api/brand-new": return\n        if path == "/api/status":')
        drift = QA.check_drift(QA.extract_manifest(src))
        self.assertTrue(any("UNCOVERED GET /api/brand-new" in d for d in drift))

    def test_stale_probe_is_reported_as_drift(self):
        src = (ROOT / "dashboard.py").read_text(encoding="utf-8")
        src = src.replace('if path == "/api/log":', 'if False: return  # /api/log removed') \
                 .replace('if LOG_PATH.exists()', 'if False and LOG_PATH.exists()')
        drift = QA.check_drift(QA.extract_manifest(src))
        self.assertTrue(any("STALE GET /api/log" in d for d in drift))

    def test_parser_refuses_silent_failure(self):
        with self.assertRaises(ValueError):
            QA.extract_manifest("def do_GET(self):\n        pass\n    def do_POST(self):\n        pass")


class LiveSweepTests(unittest.TestCase):
    """Boot the production ThreadingServer class and sweep it for real."""

    @classmethod
    def setUpClass(cls):
        DASH.Handler.port = 0
        cls.server = DASH.ThreadingServer(("127.0.0.1", 0), DASH.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"
        # ONE sweep shared by every assertion below: each sweep runs the four
        # read-only pipeline actions as real corpus subprocesses (~seconds
        # each), so three sweeps per class cost minutes of suite time for
        # read-only results that cannot differ.
        cls.results = QA.sweep(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_full_sweep_has_no_failures(self):
        results = self.results
        fails = [(v, n, d) for v, n, d in results if v == "FAIL"]
        self.assertEqual(fails, [], f"sweep failures: {fails}")
        # the sweep must actually cover the surface, not pass vacuously
        self.assertGreater(len(results), 15)

    def test_kill_switch_is_skipped_and_server_survives(self):
        results = self.results
        quit_rows = [(v, n) for v, n, _ in results if n == f"POST {QA.KILL_SWITCH}"]
        self.assertEqual(quit_rows, [("SKIP", f"POST {QA.KILL_SWITCH}")])
        # and the server is still alive afterwards — quit was never fired
        with urllib.request.urlopen(self.base + "/api/status", timeout=5) as r:
            self.assertEqual(r.status, 200)

    def test_write_actions_skipped_by_default(self):
        results = self.results
        write_rows = {n: v for v, n, _ in results if "write" in n or n.split()[-1] in QA.WRITE_ACTIONS}
        for action in QA.WRITE_ACTIONS:
            self.assertEqual(write_rows.get(f"POST {action}"), "SKIP")


if __name__ == "__main__":
    unittest.main()
