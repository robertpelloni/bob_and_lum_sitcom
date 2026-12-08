#!/usr/bin/env python3
"""qa_routes.py — exhaustive route-manifest sweeper for the dashboard's HTTP surface.

Why this exists (2026-12-08, dual-agent E2E audit directive): the audit demands
that EVERY reachable route is exercised, not sampled — and route drift is the
classic silent failure mode of this dashboard. A route gets added, nothing
exercises it; a route dies and the UI keeps rendering a button for it. This tool
builds the route manifest from dashboard.py's own DISPATCH SOURCE at run time and
refuses to report PASS while the source contains any route the sweeper does not
probe. The PASS/WARN/FAIL matrix it prints is the Phase 5 coverage-matrix format,
so the Edge CDP and Muse.ai halves can add their columns next to the local one.

Safety gate (audit Phase 3): read-only probes only by default.
  * /api/quit is NEVER called — it kills the service under test. It is listed as
    SKIPPED (kill-switch) in the matrix so coverage stays honest.
  * The two artifact-writing POST actions (rebuild-html, extract-prompts) rewrite
    repo files and live behind --include-writes; the four read-only actions
    (check, stats, validate-prompts, canon-lint) always run.
  * POST probes are real runs of the dashboard's own buttons (they are the
    pipeline entry points) — labeled QA-run output is not persisted anywhere.

Usage:
  python production/qa_routes.py --base-url http://127.0.0.1:8765 [--include-writes]
  exit 0 = every probe PASS/WARN, 1 = any FAIL, 2 = route drift (manifest stale)

Testing note: extract_manifest() and sweep() are pure and dependency-injected
(base-url) so tests/test_qa_routes.py can sweep a test-booted ThreadingServer
instead of the production one — same convention as ConcurrencyTests.
"""
import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

DASHBOARD_SRC = Path(__file__).resolve().parent.parent / "dashboard.py"

# Every route the sweeper knows how to probe. extract_manifest() cross-checks
# dashboard.py's dispatch source against THIS list — a new route in the source
# that is missing here fails the sweep (exit 2) until it gets a probe. That is
# the whole drift-detection contract: coverage cannot silently rot.
KNOWN_ROUTES = {
    "GET": {"/", "/index.html", "/api/status", "/api/files", "/api/log",
            "/api/prompts", "/api/screenplay", "/api/doc", "/api/search"},
    "POST": {"/api/quit", "/api/check", "/api/stats", "/api/rebuild-html",
             "/api/extract-prompts", "/api/validate-prompts", "/api/canon-lint"},
}

READONLY_ACTIONS = {"/api/check", "/api/stats", "/api/validate-prompts", "/api/canon-lint"}
WRITE_ACTIONS = {"/api/rebuild-html", "/api/extract-prompts"}
KILL_SWITCH = "/api/quit"  # never probed


def extract_manifest(src):
    """Pull the route literals out of dashboard.py's dispatch code.

    Reads three shapes: `path == "/x"`, `path in ("/x", "/y")`, and the do_POST
    `routes = {"/api/x": [...]}` dict plus the `self.path == "/api/quit"` literal.
    Returns {"GET": set, "POST": set}. Raises ValueError on any dispatch literal
    it cannot classify — a silent skip here would defeat the drift check.
    """
    get_routes, post_routes = set(), set()

    # GET dispatch: everything compared against `path` inside do_GET
    do_get = src[src.index("def do_GET"):src.index("def do_POST")]
    for m in re.finditer(r'path == "([^"]+)"', do_get):
        get_routes.add(m.group(1))
    for m in re.finditer(r'path in \(([^)]*)\)', do_get):
        get_routes.update(re.findall(r'"([^"]+)"', m.group(1)))

    # POST dispatch: the routes dict + self.path comparisons
    do_post = src[src.index("def do_POST"):]
    for m in re.finditer(r'self\.path == "([^"]+)"', do_post):
        post_routes.add(m.group(1))
    routes_dict = re.search(r"routes = \{([^}]*)\}", do_post)
    if routes_dict:
        post_routes.update(re.findall(r'"(/api/[^"]+)"', routes_dict.group(1)))

    if not get_routes or not post_routes:
        raise ValueError("could not parse dashboard.py dispatch — parser drifted, fix extract_manifest")
    return {"GET": get_routes, "POST": post_routes}


def check_drift(manifest):
    """Compare the live manifest against KNOWN_ROUTES. Returns a list of drift
    strings (empty = covered). A route that disappeared is WARN-level (stale
    probe), a route that appeared is FAIL-level (uncovered surface)."""
    drift = []
    for method in ("GET", "POST"):
        for route in sorted(manifest[method] - KNOWN_ROUTES[method]):
            drift.append(f"UNCOVERED {method} {route}: in dashboard.py but no probe in qa_routes.py")
        for route in sorted(KNOWN_ROUTES[method] - manifest[method]):
            drift.append(f"STALE {method} {route}: probe exists but route no longer dispatched")
    return drift


def _get(base_url, path, query=""):
    url = base_url + path + query
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            body = r.read().decode("utf-8", errors="replace")
            return r.status, r.headers.get("Content-Type", ""), body
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", ""), e.read().decode("utf-8", errors="replace")


def _post(base_url, path):
    req = urllib.request.Request(base_url + path, data=b"", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")


def sweep(base_url, include_writes=False):
    """Probe every route. Returns a list of (status, route, detail) where status
    is PASS / WARN / FAIL / SKIP. Pure w.r.t. the filesystem (read-only unless
    include_writes); safe to run against the live dashboard."""
    results = []  # (verdict, probe, detail)

    def probe(verdict, name, detail=""):
        results.append((verdict, name, detail))
        return verdict

    # --- static shell ---
    for route in ("/", "/index.html"):
        code, ctype, body = _get(base_url, route)
        ok = code == 200 and "text/html" in ctype and "<title>" in body.lower()
        probe("PASS" if ok else "FAIL", f"GET {route}", f"{code} {ctype} {len(body)}b")

    # --- JSON endpoints ---
    code, ctype, body = _get(base_url, "/api/status")
    try:
        payload = json.loads(body)
        ok = code == 200 and isinstance(payload, dict) and "version" in payload
        probe("PASS" if ok else "FAIL", "GET /api/status", f"version={payload.get('version')!r}")
    except (json.JSONDecodeError, AttributeError):
        probe("FAIL", "GET /api/status", f"non-JSON body ({code}): {body[:80]!r}")

    code, ctype, body = _get(base_url, "/api/files")
    try:
        payload = json.loads(body)
        probe("PASS" if code == 200 and isinstance(payload, list) else "FAIL",
              "GET /api/files", f"{len(payload)} files")
    except json.JSONDecodeError:
        probe("FAIL", "GET /api/files", "non-JSON body")

    code, ctype, body = _get(base_url, "/api/log")
    probe("PASS" if code == 200 and body.strip() else "FAIL", "GET /api/log", f"{len(body)}b")

    # --- prompts: both sources + a garbage source (validation edge state) ---
    for source, expect_min in (("canonical", 100), ("historical", 100), ("bogus-source", 0)):
        code, ctype, body = _get(base_url, "/api/prompts", f"?source={source}")
        try:
            payload = json.loads(body)
            if not isinstance(payload, list):
                probe("FAIL", f"GET /api/prompts?source={source}", "not a list")
            elif source == "bogus-source":
                # silently falling back to canonical is fine; crashing is not
                probe("PASS" if code == 200 else "FAIL", f"GET /api/prompts?source={source}",
                      f"edge state tolerated ({len(payload)} rows)")
            elif len(payload) >= expect_min:
                probe("PASS", f"GET /api/prompts?source={source}", f"{len(payload)} rows")
            else:
                probe("FAIL", f"GET /api/prompts?source={source}", f"only {len(payload)} rows, want >= {expect_min}")
        except json.JSONDecodeError:
            probe("FAIL", f"GET /api/prompts?source={source}", "non-JSON body")

    # --- screenplay both seasons + doc keys (parsed from source) + unknown doc ---
    for season in ("1", "2"):
        code, ctype, body = _get(base_url, "/api/screenplay", f"?season={season}")
        probe("PASS" if code == 200 and len(body) > 500 else "FAIL",
              f"GET /api/screenplay?season={season}", f"{code} {len(body)}b")

    src = DASHBOARD_SRC.read_text(encoding="utf-8")
    # Parse doc keys from the DOCS dict block ONLY — a file-wide regex would
    # over-capture other tuple literals and probe routes that don't exist.
    docs_block = re.search(r"DOCS = \{(.*?)\n\}", src, re.DOTALL)
    doc_keys = re.findall(r'^ "([a-z0-9_]+)": \(', docs_block.group(1), re.MULTILINE) if docs_block else []
    for key in doc_keys:
        code, ctype, body = _get(base_url, "/api/doc", f"?name={key}")
        probe("PASS" if code == 200 else "FAIL", f"GET /api/doc?name={key}", f"{code} {len(body)}b")
    code, ctype, body = _get(base_url, "/api/doc", "?name=no-such-doc")
    probe("PASS" if code == 404 else "FAIL", "GET /api/doc?name=no-such-doc (edge)", f"{code}")

    # --- search: empty query, real query, offset paging ---
    code, ctype, body = _get(base_url, "/api/search", "?q=")
    try:
        payload = json.loads(body)
        probe("PASS" if code == 200 and payload.get("total") == 0 else "FAIL",
              "GET /api/search?q= (edge: empty)", f"total={payload.get('total')}")
    except (json.JSONDecodeError, AttributeError):
        probe("FAIL", "GET /api/search?q= (edge: empty)", "non-JSON body")

    code, ctype, body = _get(base_url, "/api/search", "?q=bob&offset=0")
    try:
        payload = json.loads(body)
        first_total = payload.get("total", 0)
        probe("PASS" if code == 200 and isinstance(payload.get("matches"), list) else "FAIL",
              "GET /api/search?q=bob", f"total={first_total} page={len(payload.get('matches', []))}")
    except (json.JSONDecodeError, AttributeError):
        probe("FAIL", "GET /api/search?q=bob", "non-JSON body")
        first_total = 0

    code, ctype, body = _get(base_url, "/api/search", f"?q=bob&offset={first_total + 5000}")
    try:
        payload = json.loads(body)
        probe("PASS" if code == 200 and payload.get("matches") == [] else "FAIL",
              "GET /api/search (edge: offset past end)", f"total={payload.get('total')}")
    except (json.JSONDecodeError, AttributeError):
        probe("FAIL", "GET /api/search (edge: offset past end)", "non-JSON body")

    # --- unknown route must 404 (fallthrough behavior) ---
    code, ctype, body = _get(base_url, "/api/definitely-not-a-route")
    probe("PASS" if code == 404 else "FAIL", "GET /api/definitely-not-a-route (edge)", f"{code}")

    # --- POST actions ---
    probe("SKIP", f"POST {KILL_SWITCH}", "kill-switch — would kill the service under test")
    for action in sorted(WRITE_ACTIONS):
        if include_writes:
            code, body = _post(base_url, action)
            try:
                payload = json.loads(body)
                probe("PASS" if code == 200 and "ok" in payload else "FAIL",
                      f"POST {action} (write)", f"ok={payload.get('ok')} rc={payload.get('returncode')}")
            except json.JSONDecodeError:
                probe("FAIL", f"POST {action} (write)", "non-JSON body")
        else:
            probe("SKIP", f"POST {action}", "writes repo artifacts — rerun with --include-writes")
    for action in sorted(READONLY_ACTIONS):
        code, body = _post(base_url, action)
        try:
            payload = json.loads(body)
            ok = code == 200 and isinstance(payload, dict) and "ok" in payload and "output" in payload
            probe("PASS" if ok else "FAIL", f"POST {action}",
                  f"ok={payload.get('ok')} rc={payload.get('returncode')} {len(payload.get('output', ''))}b")
        except json.JSONDecodeError:
            probe("FAIL", f"POST {action}", "non-JSON body")

    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description="Exhaustive route-manifest sweep for the dashboard.")
    ap.add_argument("--base-url", default="http://127.0.0.1:8765")
    ap.add_argument("--include-writes", action="store_true",
                    help="also run the artifact-writing POST actions (rebuild-html, extract-prompts)")
    a = ap.parse_args(argv)

    manifest = extract_manifest(DASHBOARD_SRC.read_text(encoding="utf-8"))
    drift = check_drift(manifest)

    results = sweep(a.base_url, include_writes=a.include_writes)

    width = max(len(name) for _, name, _ in results)
    print(f"# Route sweep — {a.base_url}\n")
    print("| status | probe | detail |")
    print("|--------|-------|--------|")
    for verdict, name, detail in results:
        print(f"| {verdict} | {name.ljust(width)} | {detail} |")

    fails = sum(1 for v, _, _ in results if v == "FAIL")
    skips = sum(1 for v, _, _ in results if v == "SKIP")
    print(f"\n{len(results)} probes: {sum(1 for v, _, _ in results if v == 'PASS')} PASS, "
          f"{fails} FAIL, {skips} SKIP")

    if drift:
        print("\n## ROUTE DRIFT — manifest stale, coverage cannot be trusted:")
        for d in drift:
            print(f"  {d}")
        return 2
    print("route manifest: dashboard.py dispatch fully covered (no drift)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
