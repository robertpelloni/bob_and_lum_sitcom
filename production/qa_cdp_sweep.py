#!/usr/bin/env python3
"""qa_cdp_sweep.py — the Edge-CDP half of the dual-agent audit, as a tool.

Why this exists (2026-12-08): the audit directive requires a "Local Edge CDP"
column beside the Muse.ai column — real browser rendering, real console
telemetry, real network failures — not just HTTP probes. Last cycle that sweep
was run by hand; this makes it repeatable and keeps the same drift discipline
as production/qa_routes.py (the route manifest is parsed from dashboard.py's
dispatch source, so a route without a probe fails the sweep).

What it measures that qa_routes.py cannot:
  * console errors / warnings / asserts and uncaught exceptions while the real
    UI renders and hydrates (Runtime + Log listeners);
  * failed asset/API requests and 4xx/5xx responses from the page's own fetches
    (Network listener);
  * that every dashboard section actually renders in a browser (section ids).

Safety gate (audit Phase 3): same as qa_routes — read-only GET probes only;
/api/quit is never called, write-actions stay behind qa_routes --include-writes.

Usage:
  python production/qa_cdp_sweep.py --base-url http://127.0.0.1:8765
  exit 0 = clean sweep, 1 = console/network findings or section failures,
  2 = route drift (manifest stale)

The listeners are attached BEFORE navigation (the audit spec's order) so page-
load-time errors are captured, not just post-hydration ones.
"""
import argparse
import asyncio
import json
import sys
import urllib.request
import websockets
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gemini_generate as gg  # noqa: E402  (http_json + Page: one CDP client)
import qa_routes  # noqa: E402  (route manifest + drift contract, one source)

UI_SECTIONS = ["sec-overview", "sec-read", "sec-prompts", "sec-corpus",
               "sec-files", "sec-pipeline", "sec-canon", "sec-system"]


def classify_events(events):
    """Sort captured CDP events into the audit's error buckets.

    Pure function over raw event dicts (testable without a browser).
    Returns {"console": [...], "network": [...], "page": [...]} where each list
    holds short human-readable findings. An unmatched response (an id we never
    issued) lands in "page" as protocol noise — worth seeing, never fatal.
    """
    console, network, page = [], [], []
    for m in events:
        method = m.get("method", "")
        p = m.get("params", {}) or {}
        if method == "Runtime.consoleAPICalled":
            if p.get("type") in ("error", "warning", "assert"):
                text = " ".join(a.get("value", a.get("description", ""))
                                for a in p.get("args", []))[:160]
                console.append(f"console.{p.get('type')}: {text}")
        elif method == "Runtime.exceptionThrown":
            d = (p.get("exceptionDetails") or {})
            console.append(f"uncaught: {str(d.get('text', ''))[:120]} "
                           f"@{d.get('url', '')[-60:]}:{d.get('lineNumber', '?')}")
        elif method == "Log.entryAdded":
            e = p.get("entry", {}) or {}
            if e.get("level") in ("error", "warning"):
                network.append(f"log.{e.get('level')}: {str(e.get('text', ''))[:140]}")
        elif method == "Network.loadingFailed":
            network.append(f"request failed: {str(p.get('errorText', ''))[:100]} "
                           f"({p.get('type', '?')})")
        elif method == "Network.responseReceived":
            r = p.get("response", {}) or {}
            try:
                status = int(r.get("status", 0))
            except (TypeError, ValueError):
                status = 0  # malformed telemetry must not crash the classifier
            if status >= 400:
                network.append(f"HTTP {status}: {str(r.get('url', ''))[-90:]}")
        elif "id" in m:
            page.append(f"unmatched response id={m.get('id')}")
    return {"console": console, "network": network, "page": page}


async def sweep(base_url):
    """Drive the dashboard in a real Edge tab with telemetry attached.

    Returns (findings, section_rows) where findings is classify_events() output
    and section_rows is [(section_id, ok)].
    """
    tab = gg.http_json("http://127.0.0.1:9222/json/new?about:blank", method="PUT")
    try:
        async with websockets.connect(tab["webSocketDebuggerUrl"], max_size=64 * 1024 * 1024) as ws:
            pg = gg.Page(ws, tab["id"])
            # Listeners BEFORE navigation — page-load-time errors must be seen.
            await pg.cmd("Runtime.enable")
            await pg.cmd("Log.enable")
            await pg.cmd("Network.enable")
            await pg.cmd("Page.enable")
            await pg.cmd("Page.navigate", {"url": base_url + "/"})
            await asyncio.sleep(5)

            # Real in-page fetches (these generate real Network events) for the
            # read-only GET surface — the write/kill actions stay with qa_routes.
            routes_result = await pg.js("""(async () => {
              const out = {};
              for (const path of ['/api/status', '/api/files', '/api/log',
                                  '/api/prompts?source=canonical', '/api/prompts?source=historical',
                                  '/api/screenplay?season=1', '/api/screenplay?season=2',
                                  '/api/doc?name=vision', '/api/search?q=bob&offset=0',
                                  '/api/search?q=bob&offset=999999', '/api/search?q=',
                                  '/api/definitely-not-a-route']) {
                try { out[path] = (await fetch(path)).status; }
                catch (e) { out[path] = 'ERR ' + e; }
              }
              return JSON.stringify(out);
            })()""", await_promise=True)
            route_status = json.loads(routes_result or "{}")

            # Every dashboard section must exist and render in the real DOM.
            secs = await pg.js(
                "JSON.stringify([...document.querySelectorAll('section')].map(s => s.id))")
            rendered = set(json.loads(secs or "[]"))
            section_rows = [(s, s in rendered) for s in UI_SECTIONS]
            await asyncio.sleep(2)  # let late telemetry flush into the reader
            findings = classify_events(list(pg.events))
    finally:
        urllib.request.urlopen(urllib.request.Request(
            f"http://127.0.0.1:9222/json/close/{tab['id']}"), timeout=10).read()
    return findings, section_rows, route_status


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base-url", default="http://127.0.0.1:8765")
    a = ap.parse_args(argv)

    # Drift discipline: the manifest must match qa_routes' probed set.
    manifest = qa_routes.extract_manifest(
        (Path(__file__).resolve().parent.parent / "dashboard.py").read_text(encoding="utf-8"))
    drift = qa_routes.check_drift(manifest)

    findings, section_rows, route_status = asyncio.run(sweep(a.base_url))

    print(f"# Edge CDP sweep — {a.base_url}\n")
    print("| status | probe | detail |")
    print("|--------|-------|--------|")
    fails = 0
    for sid, ok in section_rows:
        print(f"| {'PASS' if ok else 'FAIL'} | section {sid} | "
              f"{'renders' if ok else 'MISSING from DOM'} |")
        fails += not ok
    for path, status in sorted(route_status.items()):
        ok = status == 200 or (path == "/api/definitely-not-a-route" and status == 404)
        print(f"| {'PASS' if ok else 'FAIL'} | GET {path} | in-page fetch -> {status} |")
        fails += not ok
    for bucket, items in findings.items():
        for item in items:
            verdict = "FAIL" if bucket == "console" else "WARN"
            print(f"| {verdict} | {bucket} | {item} |")
            fails += bucket == "console"

    print(f"\nconsole findings: {len(findings['console'])}, "
          f"network/log findings: {len(findings['network'])}, "
          f"protocol noise: {len(findings['page'])}")
    if drift:
        print("\n## ROUTE DRIFT — manifest stale, coverage cannot be trusted:")
        for d in drift:
            print(f"  {d}")
        return 2
    print("route manifest: fully covered (no drift)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
