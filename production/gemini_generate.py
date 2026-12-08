#!/usr/bin/env python3
"""Gemini video-clip generation harness (Edge CDP) for Bob & Lum production.

Why this exists: the Nov 22 manual browser pass proved the recipe (fresh chat
per clip, 4 reference photos, verbatim dialogue) but every clip took a human
driving the browser, and the downloads landed where the harness couldn't reach.
Robert greenlit the download route on Dec 7, so generation + capture is now
fully scriptable: generate in his signed-in Edge via CDP, download the result,
and move it into production/S1E1/clips/.

Hard rules encoded here (from production/PRODUCTION.md lessons):
  * ONE fresh Gemini chat per clip — same-chat generations go cumulative
    (10s/20s/30s with replayed dialogue).
  * 4 reference photos re-attached every time (likeness correctness depends on it).
  * Dialogue in the prompt stays VERBATIM from shotlist.csv. Never rewritten.
  * Output label discipline: these ARE Gemini output, so nothing to relabel.
    If this harness is ever pointed at another generator, the filename and
    tracker must say so (never label non-Gemini output as Gemini).

Usage:
  python production/gemini_generate.py --clip E1-11 [--dry-run]
  python production/gemini_generate.py --batch 11-18            (inclusive range)
  python production/gemini_generate.py --batch 1-14 --episode S1E2

Safety: read-only against Gemini (generates + downloads only). Each run opens
its own tab(s) on :9222 and closes only those. Existing user tabs untouched.
"""
import argparse
import asyncio
import csv
import io
import json
import pathlib
import shutil
import time
import urllib.request

import websockets

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
EPISODES_DIR = REPO_ROOT / "production"
DEFAULT_EPISODE = "S1E1"
DOWNLOADS = pathlib.Path(r"C:\Users\hyper\Downloads")
CDP = "http://127.0.0.1:9222"

# The 4 reference photos of record (real photos + commercial frame), per the
# corrected-refs recipe that produced the likeness-verified E1-01..E1-10 batch.
REFS = [
    REPO_ROOT / "production" / "refs" / "actual-bob-portrait.jpg",
    REPO_ROOT / "production" / "refs" / "actual-lum-front.jpg",
    REPO_ROOT / "production" / "refs" / "actual-duo.jpg",
    REPO_ROOT / "production" / "refs" / "commercial-classic-sitcom-frame.jpg",
]

GEN_TIMEOUT_S = 420  # generation observed minutes-long; 7 min ceiling per clip


def http_json(url, method="GET"):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def shotlist_path(episode):
    return EPISODES_DIR / episode / "shotlist.csv"


def clips_dir(episode):
    return EPISODES_DIR / episode / "clips"


def shotlist_rows(episode):
    path = shotlist_path(episode)
    if not path.exists():
        raise SystemExit(f"no shotlist at {path} (episode {episode} not prepared)")
    rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8"))))
    return rows[0], rows[1:]


def load_clip(clip_id, episode=DEFAULT_EPISODE):
    hdr, rows = shotlist_rows(episode)
    for r in rows:
        if r and r[0] == clip_id:
            return dict(zip(hdr, r))
    raise SystemExit(f"{clip_id} not in {episode} shotlist")


def resolve_batch(episode, lo, hi):
    """Map a numeric range onto the episode's clip IDs (title cards excluded).

    IDs are taken from the shotlist itself — S1E1 clips are E1-xx and S1E2
    clips are E2-xx, so hardcoding a prefix would break every new episode.
    """
    hdr, rows = shotlist_rows(episode)
    kind_idx = hdr.index("kind")
    out = []
    for r in rows:
        if not r:
            continue
        clip_id = r[0]
        tail = clip_id.rsplit("-", 1)[-1]
        if not tail.isdigit() or r[kind_idx] == "title card":
            continue
        if lo <= int(tail) <= hi:
            out.append(clip_id)
    return out


class Page:
    """Thin async CDP wrapper over one websocket.

    A background reader routes every message: responses resolve their pending
    future by id, events are handled as they arrive. (Dispatching only inside
    cmd() deadlocked on async events like Page.fileChooserOpened — the chooser
    event fires BETWEEN commands and used to sit unread in the socket buffer.)
    """

    def __init__(self, ws, tab_id):
        self.ws = ws
        self.tab_id = tab_id
        self.seq = 0
        self.pending = {}
        self.reader = asyncio.ensure_future(self._read_loop())

    async def _read_loop(self):
        while True:
            try:
                m = json.loads(await self.ws.recv())
            except Exception:
                break
            if "id" in m and m["id"] in self.pending:
                self.pending.pop(m["id"]).set_result(m)

    async def cmd(self, method, params=None):
        self.seq += 1
        mid = self.seq
        fut = asyncio.get_running_loop().create_future()
        self.pending[mid] = fut
        await self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        return await fut

    async def js(self, expr, await_promise=False):
        r = await self.cmd("Runtime.evaluate", {"expression": expr, "awaitPromise": await_promise, "returnByValue": True})
        res = r.get("result", {}).get("result", {})
        return res.get("value")


async def generate_clip(clip_id, episode=DEFAULT_EPISODE, dry_run=False):
    clip = load_clip(clip_id, episode)
    prompt = clip["prompt"]
    print(f"\n=== {clip_id}: {clip['action'][:80]}...")
    if dry_run:
        print(f"[dry-run] prompt {len(prompt)} chars, refs {[p.name for p in REFS]}")
        return None
    for p in REFS:
        if not p.exists():
            raise SystemExit(f"missing reference photo: {p}")

    before = {p.name for p in DOWNLOADS.glob("*")}
    tab = http_json(f"{CDP}/json/new?https://gemini.google.com/app", method="PUT")
    try:
        async with websockets.connect(tab["webSocketDebuggerUrl"], max_size=64 * 1024 * 1024) as ws:
            pg = Page(ws, tab["id"])
            await pg.cmd("Runtime.enable")
            await pg.cmd("Page.enable")
            await pg.cmd("DOM.enable")
            await pg.cmd("Page.setInterceptFileChooserDialog", {"enabled": True})

            # Fresh chat = the whole point; wait for the composer to exist.
            for _ in range(30):
                await asyncio.sleep(2)
                if await pg.js("!!document.querySelector('[contenteditable=true]')"):
                    break
            else:
                raise RuntimeError("composer never appeared")

            # 1) Attach the 4 reference photos. The chooser-interception route
            #    never fires in this Edge build (no Page.fileChooserOpened), and
            #    the hidden input[type=file] elements only materialize once the
            #    upload surface is engaged — so open the tools menu and drive a
            #    REAL mouse click on "Upload files" (element.click() is not
            #    enough for this surface), then feed the inputs directly and
            #    verify chips appear. If the first input registers nothing,
            #    try the others.
            await pg.js("""(()=>{
              const btn = [...document.querySelectorAll('button,[role=button]')].find(b => /upload & tools/i.test((b.getAttribute('aria-label')||'')+(b.textContent||'')));
              if (!btn) return 'no tools button';
              btn.click(); return 'menu opened';
            })()""")
            await asyncio.sleep(2)
            rect = await pg.js("""(()=>{
              const els = [...document.querySelectorAll('div,span,button,li,[role=menuitem]')].filter(e => {
                if (!e.offsetParent) return false;
                const own = [...e.childNodes].filter(n=>n.nodeType===3).map(n=>n.textContent.trim()).join(' ').trim();
                return /^upload files?$/i.test(own);
              });
              if (!els.length) return null;
              const r = els[0].getBoundingClientRect();
              return JSON.stringify({x: r.x + r.width/2, y: r.y + r.height/2});
            })()""")
            if not rect:
                raise RuntimeError("no Upload files item in tools menu")
            pt = json.loads(rect)
            for ev in ("mouseMoved", "mousePressed", "mouseReleased"):
                await pg.cmd("Input.dispatchMouseEvent", {"type": ev, "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})
            await asyncio.sleep(6)
            doc = await pg.cmd("DOM.getDocument", {"depth": 0})
            node_ids = (await pg.cmd("DOM.querySelectorAll",
                {"nodeId": doc["result"]["root"]["nodeId"], "selector": "input[type=file]"}))["result"]["nodeIds"]
            if not node_ids:
                raise RuntimeError("no input[type=file] in the composer")
            attached = False
            for nid in node_ids:
                await pg.cmd("DOM.setFileInputFiles", {"files": [str(p) for p in REFS], "nodeId": nid})
                await asyncio.sleep(4)
                # Chips render as thumbnail imgs near the composer; count growth.
                imgs = await pg.js("document.querySelectorAll('img').length")
                if (imgs or 0) >= 4:
                    attached = True
                    print(f"  refs attached: 4 (via input node {nid}, imgs={imgs})")
                    break
            if not attached:
                raise RuntimeError("file inputs accepted nothing — refs did not attach")
            await asyncio.sleep(3)

            # 2) Select the Create video tool (mode), via Upload & tools menu.
            got = await pg.js("""(()=>{
              const btn = [...document.querySelectorAll('button,[role=button]')].find(b => /upload & tools/i.test((b.getAttribute('aria-label')||'')+(b.textContent||'')));
              if (!btn) return 'no tools button';
              btn.click(); return 'menu opened';
            })()""")
            print("  tools2:", got)
            await asyncio.sleep(2)
            got = await pg.js("""(()=>{
              const els = [...document.querySelectorAll('div,span,button,li,[role=menuitem]')].filter(e => {
                if (!e.offsetParent) return false;
                const own = [...e.childNodes].filter(n=>n.nodeType===3).map(n=>n.textContent.trim()).join(' ').trim();
                return /^create video$/i.test(own);
              });
              if (!els.length) return 'no Create video item';
              els[0].click(); return 'Create video selected';
            })()""")
            print("  mode:", got)
            await asyncio.sleep(3)

            # 3) Type the VERBATIM prompt into the composer and send.
            await pg.js("document.querySelector('[contenteditable=true]').focus()")
            await pg.cmd("Input.insertText", {"text": prompt})
            await asyncio.sleep(2)
            sent = await pg.js("""(()=>{
              const btns = [...document.querySelectorAll('button,[role=button]')].filter(b => b.offsetParent && /send/i.test((b.getAttribute('aria-label')||'')+(b.title||'')));
              if (!btns.length) return 'no send button';
              btns[btns.length-1].click(); return 'sent';
            })()""")
            print("  send:", sent)

            # 4) Wait for generation: video element w/ src = done.
            t0 = time.time()
            while time.time() - t0 < GEN_TIMEOUT_S:
                await asyncio.sleep(10)
                state = await pg.js("""(()=>{
                  const v = document.querySelectorAll('video').length;
                  const t = (document.body.innerText||'');
                  const failed = /something went wrong|try again|didn'?t generate|unable to|refused|blocked/i.test(t);
                  return JSON.stringify({videos: v, failed: failed});
                })()""")
                st = json.loads(state or "{}")
                if st.get("videos"):
                    print(f"  generated in {int(time.time()-t0)}s")
                    break
                if st.get("failed"):
                    raise RuntimeError("generation failed (UI error text present)")
            else:
                raise RuntimeError(f"generation timed out after {GEN_TIMEOUT_S}s")

            # 5) Download via its button; the tab must stay alive while the
            #    transfer starts (closing it early silently cancels the fetch).
            await pg.js("""(()=>{
              const btns = [...document.querySelectorAll('button,[role=button]')].filter(b => /download video/i.test((b.getAttribute('aria-label')||'')+(b.textContent||'')));
              if (!btns.length) return 'no download button';
              btns[0].click(); return 'download clicked';
            })()""")
            await asyncio.sleep(14)
    finally:
        urllib.request.urlopen(urllib.request.Request(f"{CDP}/json/close/{tab['id']}"), timeout=10).read()

    # 6) Collect the downloaded file and move it to its clip name.
    for _ in range(20):
        time.sleep(3)
        new = {p.name for p in DOWNLOADS.glob("*")} - before
        final = [n for n in new if n.endswith(".mp4")]
        if final and not any(n.endswith((".crdownload", ".tmp")) for n in new):
            src = DOWNLOADS / sorted(final)[0]
            dst = clips_dir(episode) / f"{clip_id}.mp4"
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            print(f"  saved -> {dst.relative_to(REPO_ROOT)} ({dst.stat().st_size} bytes)")
            return dst
    raise RuntimeError("download never landed in Downloads")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clip", help="clip id, e.g. E1-11")
    ap.add_argument("--batch", help="inclusive numeric range like 11-18 (IDs from the shotlist)")
    ap.add_argument("--episode", default=DEFAULT_EPISODE,
                    help="production episode dir (default S1E1; S1E2 shotlist is ready)")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.clip:
        ids = [a.clip]
    elif a.batch:
        lo, hi = (int(x) for x in a.batch.split("-"))
        ids = resolve_batch(a.episode, lo, hi)
        if not ids:
            ap.error(f"no clips in {a.episode} shotlist for range {a.batch}")
    else:
        ap.error("--clip or --batch required")
    for cid in ids:
        try:
            asyncio.run(generate_clip(cid, a.episode, dry_run=a.dry_run))
        except Exception as e:  # keep the batch going; report per clip
            print(f"  !! {cid} FAILED: {e}")


if __name__ == "__main__":
    main()
