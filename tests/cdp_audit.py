#!/usr/bin/env python3
"""CDP end-to-end audit harness for the Bob & Lum dashboard.

Why this exists: curl covers the JSON API, but the dashboard is a single-page
app whose real failure modes are JS console errors, uncaught exceptions, failed
fetches and render/hydration problems. This drives a real browser (MS Edge CDP
endpoint, default :9222) to exercise the UI the way a user does.

Safety rules baked in (they matter because :9222 is the user's live browser):
  * Opens ONE fresh tab for the audit and closes only that tab when done.
    Existing user tabs are never navigated, closed, or reloaded.
  * Read-only against the app except /api/status, /api/doc, /api/prompts and
    /api/search (GET). Pipeline actions are NOT invoked here; tests cover them.

Usage:
  python tests/cdp_audit.py [--cdp http://127.0.0.1:9222] [--url http://127.0.0.1:8765/]
Exit code 0 = no errors/warnings/failed requests observed.
"""

import argparse
import asyncio
import json
import sys
import urllib.request

import websockets

# Console levels we treat as audit failures. "warning" is included deliberately:
# deprecations and CSP warnings are exactly what an audit is meant to surface.
FAIL_LEVELS = {"error", "warning", "assert"}


def http_json(url, method="GET", data=None):
    req = urllib.request.Request(url, method=method)
    if data is not None:
        req.data = json.dumps(data).encode()
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


async def audit(cdp, target_url, dwell_s):
    # 1. Open a dedicated tab. PUT is required by modern Chromium; fall back to
    #    the legacy GET form for older endpoints.
    try:
        tab = http_json(f"{cdp}/json/new?{target_url}", method="PUT")
    except Exception:
        tab = http_json(f"{cdp}/json/new?{target_url}")
    ws_url = tab["webSocketDebuggerUrl"]
    tab_id = tab["id"]
    findings = {"console": [], "exceptions": [], "log": [], "network": [], "page": []}

    try:
        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            seq = 0

            async def send(method, params=None):
                nonlocal seq
                seq += 1
                await ws.send(json.dumps({"id": seq, "method": method, "params": params or {}}))
                return seq

            # 2. Attach listeners BEFORE any interaction so nothing slips past.
            await send("Runtime.enable")
            await send("Log.enable")
            await send("Network.enable")
            await send("Page.enable")
            await send("Page.reload", {"ignoreCache": False})

            deadline = asyncio.get_running_loop().time() + dwell_s
            while asyncio.get_running_loop().time() < deadline:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=2)
                except asyncio.TimeoutError:
                    continue
                msg = json.loads(raw)
                m = msg.get("method", "")
                p = msg.get("params", {})
                if m == "Runtime.consoleAPICalled":
                    level = p.get("type")
                    if level in FAIL_LEVELS:
                        findings["console"].append(
                            {"level": level, "args": [str(a.get("value", a.get("description", "")))[:300] for a in p.get("arguments", [])]}
                        )
                elif m == "Runtime.exceptionThrown":
                    d = p.get("exceptionDetails", {})
                    findings["exceptions"].append(
                        {"text": d.get("text", ""), "url": d.get("url", ""), "line": d.get("lineNumber"),
                         "stack": [f.get("functionName", "") for f in (d.get("stackTrace", {}).get("callFrames", []) or [])][:6]}
                    )
                elif m == "Log.entryAdded":
                    e = p.get("entry", {})
                    if e.get("level") in FAIL_LEVELS or e.get("source") in ("security", "deprecation"):
                        findings["log"].append({"level": e.get("level"), "source": e.get("source"), "text": e.get("text", "")[:300], "url": e.get("url", "")})
                elif m == "Network.loadingFailed":
                    findings["network"].append({"type": "loadingFailed", "error": p.get("errorText", ""), "url": p.get("type", "")})
                elif m == "Network.responseReceived":
                    r = p.get("response", {})
                    if r.get("status", 0) >= 400:
                        findings["network"].append({"type": "http", "status": r.get("status"), "url": r.get("url", "")})
                elif m == "Inspector.targetCrashed":
                    findings["page"].append({"event": "targetCrashed"})

            # 3. Interaction sweep: drive the SPA's own async loaders and let
            #    their failures land in the console/exception collectors above.
            for snippet in [
                "loadStatus()",
                "loadPrompts()",
                "loadFiles()",
                "loadLog()",
                "fetch('/api/search?q=adapter&offset=0').then(r=>r.json())",
                "fetch('/api/doc?name=s1').then(r=>r.text()).then(t=>{currentDocRaw=t;renderDoc();})",
            ]:
                await send("Runtime.evaluate", {"expression": snippet, "awaitPromise": True, "returnByValue": True})
                await asyncio.sleep(1.2)

            # Drain any late events before tearing down.
            end = asyncio.get_running_loop().time() + 3
            while asyncio.get_running_loop().time() < end:
                try:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=1))
                except asyncio.TimeoutError:
                    break
                m = msg.get("method", "")
                if m == "Runtime.consoleAPICalled" and msg.get("params", {}).get("type") in FAIL_LEVELS:
                    findings["console"].append({"level": msg["params"]["type"], "args": ["late"]})
                elif m == "Runtime.exceptionThrown":
                    findings["exceptions"].append({"text": msg["params"].get("exceptionDetails", {}).get("text", "late")})
    finally:
        # Close ONLY the tab we created.
        try:
            urllib.request.urlopen(urllib.request.Request(f"{cdp}/json/close/{tab_id}"), timeout=10).read()
        except Exception as e:  # noqa: BLE001 - report, never crash the audit
            findings["page"].append({"event": "tab-close-failed", "detail": str(e)[:120]})

    return findings


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", default="http://127.0.0.1:9222")
    ap.add_argument("--url", default="http://127.0.0.1:8765/")
    ap.add_argument("--dwell", type=float, default=12.0, help="seconds to listen before the interaction sweep")
    args = ap.parse_args()

    findings = asyncio.run(audit(args.cdp, args.url, args.dwell))
    print(json.dumps(findings, indent=1))
    total = sum(len(v) for v in findings.values())
    print(f"\nAUDIT RESULT: {total} finding(s)")
    sys.exit(0 if total == 0 else 1)


if __name__ == "__main__":
    main()
