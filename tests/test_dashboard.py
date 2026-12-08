"""Focused stdlib tests for v1.6.0 dashboard/pipeline behavior. Run: python -m unittest discover -s tests"""
import http.client, json, runpy, sys, threading, types, unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

def _tm(name):
    """Load a transcribeme module by path (no sys.path import surface).

    Same convention as tests/test_gemini_generate.py and tests/test_run_episode.py:
    runpy + SimpleNamespace gives identical call semantics without an import a
    static checker has to chase across a dynamic sys.path insert. run_name is
    <run_path>, so __main__ blocks stay inert.
    """
    return types.SimpleNamespace(**runpy.run_path(str(ROOT / "transcribeme" / f"{name}.py")))

def get(port, path):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", path); r = c.getresponse(); body = r.read().decode("utf-8", errors="replace"); c.close()
    return r.status, body

class DashboardApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import dashboard, socketserver
        socketserver.TCPServer.allow_reuse_address = True
        # dashboard.ThreadingServer, not bare TCPServer: the suite must run the
        # server type production runs (serial serving was a measured defect).
        cls.httpd = dashboard.ThreadingServer(("127.0.0.1", 0), dashboard.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.t = threading.Thread(target=cls.httpd.serve_forever, daemon=True); cls.t.start()
    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown(); cls.httpd.server_close()

    def test_search_pagination_total_and_offset(self):
        s, b = get(self.port, "/api/search?q=lum")
        d = json.loads(b); self.assertEqual(s, 200); self.assertIn("total", d)
        self.assertGreater(d["total"], 50); self.assertEqual(len(d["matches"]), 50)
        s2, b2 = get(self.port, "/api/search?q=lum&offset=50")
        d2 = json.loads(b2); self.assertEqual(d2["offset"], 50)
        self.assertNotEqual(d["matches"][0]["line_num"], d2["matches"][0]["line_num"])

    def test_historical_prompts_source(self):
        s, b = get(self.port, "/api/prompts?source=historical")
        d = json.loads(b); self.assertEqual(s, 200)
        if not d: self.skipTest("historical table not populated yet (run extract_kling_prompts.py)")
        self.assertTrue(all(p.get("source_file") for p in d))
        s2, b2 = get(self.port, "/api/prompts")
        self.assertEqual(len(json.loads(b2)), 102)

    def test_search_hits_carry_session_context(self):
        s, b = get(self.port, "/api/search?q=lum")
        d = json.loads(b); self.assertEqual(s, 200)
        self.assertTrue(all("session" in m for m in d["matches"]))
        self.assertTrue(any(m["session"] for m in d["matches"]), "some hit should name its session")

    def test_new_docs_in_viewer(self):
        for name in ("fold_preview", "speaker_cues"):
            s, b = get(self.port, f"/api/doc?name={name}")
            self.assertEqual(s, 200, name); self.assertGreater(len(b), 200, name)

    def test_doc_allowlist_blocks_traversal(self):
        s, _ = get(self.port, "/api/doc?name=../../dashboard.py")
        self.assertEqual(s, 404)

class ConcurrencyTests(unittest.TestCase):
    """Pin the ThreadingServer fix: one slow request must not freeze the rest.

    Before the fix (bare TCPServer) a parallel burst of 5 UI fetches
    serialized to ~3.1s wall and /api/log waited 3.1s behind /api/search's
    corpus scan. Serial serving would make every page load crawl.
    """

    def test_slow_request_does_not_block_others(self):
        import dashboard, socketserver, threading, time
        busy = threading.Event()

        class SlowHandler(dashboard.Handler):
            def do_GET(self):
                if self.path == "/api/slow-test":
                    busy.set()
                    time.sleep(1.5)          # stand-in for a corpus scan
                    return self.send_text("done")
                return self.send_text("fast")

        socketserver.TCPServer.allow_reuse_address = True
        httpd = dashboard.ThreadingServer(("127.0.0.1", 0), SlowHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True); t.start()
        try:
            timings = {}
            def hit(path):
                s0 = time.time()
                st, _ = get(port, path)
                timings[path] = (st, time.time() - s0)
            slow = threading.Thread(target=hit, args=("/api/slow-test",))
            slow.start()
            self.assertTrue(busy.wait(5), "slow request never reached the handler")
            t0 = time.time()
            st, _ = get(port, "/api/healthz")
            fast_wall = time.time() - t0
            slow.join(timeout=10)
            self.assertEqual(st, 200)
            # The fast request must NOT queue behind the 1.5s sleeper.
            self.assertLess(fast_wall, 1.0,
                            f"fast request took {fast_wall:.2f}s — server is serial again")
            self.assertEqual(timings["/api/slow-test"][0], 200)
        finally:
            httpd.shutdown(); httpd.server_close()


class PortablePathsTests(unittest.TestCase):
    def test_no_hardcoded_downloads_paths(self):
        bad = []
        for p in sorted((ROOT / "transcribeme").glob("*.py")):
            if "C:\\Users\\hyper\\Downloads" in p.read_text(encoding="utf-8", errors="replace"):
                bad.append(p.name)
        self.assertEqual(bad, [], f"hardcoded Downloads paths remain: {bad}")

class ValidatePromptsTests(unittest.TestCase):
    def test_validate_canonical_prompts(self):
        validate_prompts = _tm("validate_prompts")
        rep = validate_prompts.validate()
        self.assertEqual(rep["canonical"]["total"], 102)
        self.assertIn("with_camera_or_light", rep["canonical"])
        self.assertEqual(rep["historical"]["total"], 177)

class CanonLintTests(unittest.TestCase):
    def test_canon_lint_clean_and_dirty(self):
        canon_lint = _tm("canon_lint")
        self.assertEqual(canon_lint.check_text("Bob: I never eat Pop-Tarts.\nLUM: ok", "x.md"), [])
        self.assertTrue(canon_lint.check_text("BOB: I love Pop-Tarts for breakfast.", "x.md"))
        self.assertTrue(canon_lint.check_text("Rob: hello", "x.md"))
        self.assertEqual(canon_lint.check_repo(), [], "repo must pass its own canon gate")

class HistoricalExtractTests(unittest.TestCase):
    def test_parse_all_three_formats(self):
        ex = _tm("extract_kling_prompts")
        total = 0
        for fn in ("sitcom_bob_and_lum_DARK_KLING.md", "sitcom_bob_and_lum_episode1_kling.md", "sitcom_bob_and_lum_full_series_kling.md"):
            rows = ex.extract_historical_file(ROOT / fn)
            self.assertGreater(len(rows), 5, fn); total += len(rows)
            self.assertTrue(all(r["prompt_text"] for r in rows), fn)
        self.assertGreater(total, 50)

if __name__ == "__main__":
    unittest.main()
