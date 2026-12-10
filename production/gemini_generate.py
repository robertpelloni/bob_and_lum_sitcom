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
import collections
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
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except (OSError, json.JSONDecodeError) as e:
        # CDP endpoint down or answering non-JSON: surface a clear failure that
        # the per-clip report catches, instead of a bare URLError traceback.
        raise RuntimeError(f"CDP request failed: {url} ({e})") from e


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
            return dict(zip(hdr, r, strict=False))  # rows may drop trailing empty columns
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
        try:
            n = int(tail)  # isdigit() above makes this belt-and-braces
        except ValueError:
            continue
        if lo <= n <= hi:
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
        # CDP EVENTS (console errors, network failures, fileChooserOpened...)
        # are captured here instead of being dropped. Bounded: a long batch must
        # not leak memory, and the newest events are what forensics needs.
        self.events = collections.deque(maxlen=500)
        self.reader = asyncio.ensure_future(self._read_loop())

    async def _read_loop(self):
        while True:
            try:
                m = json.loads(await self.ws.recv())
            except Exception:
                break
            if "id" in m and m["id"] in self.pending:
                self.pending.pop(m["id"]).set_result(m)
            else:
                self.events.append(m)  # event or unmatched response
        # Reader exit = the connection is gone. WITHOUT this, an in-flight
        # cmd() future awaits forever and the whole batch hangs — and Edge
        # crashing mid-generation is exactly when that matters. Fail fast
        # with a real exception instead (pinned by tests/test_gemini_page.py).
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError("CDP connection lost mid-command"))
        self.pending.clear()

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


async def materialize_upload_inputs(pg, sleep=asyncio.sleep):
    """Open the upload surface and return the hidden input[type=file] node ids.

    Why this is a standalone function (2026-12-08): the UI-drift ladder is the
    harness's most fragile logic — which attempt clicks what, when the
    seen-label list resets, when to give up. That control flow is pure
    orchestration and is now contract-tested against a fake CDP page
    (tests/test_gemini_attach.py); only the embedded JS selectors still need
    live validation against Edge. `sleep` is injectable so tests don't wait out
    the real UI timing (the live ladder genuinely waits 2-6s per step).
    Returns the node ids; raises RuntimeError when the surface never
    materializes inputs (the message names what was tried).
    """
    # UI DRIFT DEFENSE (2026-12-08): the upload row's LABEL keeps
    # changing ("Upload files" -> "Files" -> "More uploads"), and a plain
    # text search collides with the sidebar's own "Files" link — clicking
    # that navigates away and kills the chat. Container-scoping also
    # proved fragile (menu rows and the anchor row are not always in the
    # same wrapper). The robust handle is a VISIBILITY DELTA: mark every
    # element visible BEFORE the menu opens, then only ever click
    # elements that appeared AFTER. Sidebar = old = untouchable.
    async def mark_and_open_menu():
        return await pg.js("""(()=>{
          const btn = [...document.querySelectorAll('button,[role=button]')].find(b => /upload & tools/i.test((b.getAttribute('aria-label')||'')+(b.textContent||'')));
          if (!btn) return 'no tools button';
          for (const e of document.querySelectorAll('[data-pre]')) e.removeAttribute('data-pre');
          for (const e of document.querySelectorAll('*')) if (e.offsetParent) e.setAttribute('data-pre','1');
          btn.click(); return 'menu opened';
        })()""")

    async def find_fresh_upload_row(seen_labels):
        return await pg.js("""(()=>{
          const own = e => [...e.childNodes].filter(n=>n.nodeType===3).map(n=>n.textContent.trim()).join(' ').trim();
          const seen = %s;
          const fresh = [...document.querySelectorAll('*')].filter(e => e.offsetParent && !e.hasAttribute('data-pre'));
          const pats = [/upload/i, /^files?$/i, /^more uploads?$/i];
          const hits = fresh.filter(e => { const t = own(e); return t && !seen.includes(t) && pats.some(p => p.test(t)); });
          if (!hits.length) return null;
          hits.sort((a,b) => (pats.findIndex(p=>p.test(own(a))) - pats.findIndex(p=>p.test(own(b)))) || (a.contains(b) ? 1 : -1));
          const r = hits[0].getBoundingClientRect();
          return JSON.stringify({x: r.x + r.width/2, y: r.y + r.height/2, label: own(hits[0])});
        })()""" % json.dumps(seen_labels))

    clicked_labels = []
    node_ids = []
    # Up to 3 attempts: (0) menu row -> maybe a submenu, (1) submenu row
    # using the SAME delta (its rows appeared after the first click),
    # (2) hard reset: Escape, re-mark, search again with a clean slate.
    for attempt in range(3):
        if attempt == 0:
            got = await mark_and_open_menu()
            if got != "menu opened":
                raise RuntimeError(f"tools menu did not open: {got}")
            await sleep(2)
        elif attempt == 2:
            await pg.cmd("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            await pg.cmd("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            await sleep(1)
            clicked_labels = []
            got = await mark_and_open_menu()
            if got != "menu opened":
                raise RuntimeError(f"tools menu did not reopen: {got}")
            await sleep(2)
        rect = await find_fresh_upload_row(clicked_labels)
        if not rect:
            doc = await pg.cmd("DOM.getDocument", {"depth": 0})
            node_ids = (await pg.cmd("DOM.querySelectorAll",
                {"nodeId": doc["result"]["root"]["nodeId"], "selector": "input[type=file]"}))["result"].get("nodeIds") or []
            if node_ids:
                break  # inputs materialized without a further click
            continue
        try:
            pt = json.loads(rect)
        except (json.JSONDecodeError, TypeError):
            print(f"  upload item: unparseable hit {rect!r}; skipping attempt")
            continue
        clicked_labels.append(pt.get("label"))
        print(f"  upload item (attempt {attempt}): {pt.get('label')!r}")
        for ev in ("mouseMoved", "mousePressed", "mouseReleased"):
            await pg.cmd("Input.dispatchMouseEvent", {"type": ev, "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})
        await sleep(6)
        doc = await pg.cmd("DOM.getDocument", {"depth": 0})
        node_ids = (await pg.cmd("DOM.querySelectorAll",
            {"nodeId": doc["result"]["root"]["nodeId"], "selector": "input[type=file]"}))["result"].get("nodeIds") or []
        if node_ids:
            break
    if not node_ids:
        raise RuntimeError("no input[type=file] materialized after upload-row clicks")
    return node_ids


async def page_diag(pg, tail=500):
    """Last slice of the page's visible text, flattened for one-line errors.

    Why: the 2026-12-08 E1-11 pilot died at the generation timeout with an
    opaque message while the actual cause (sign-in wall / provider gating /
    slow render) sat on the page unread. Every failure path now carries the
    page state it died on — diagnose at the failure site, not on the next run.
    """
    txt = await pg.js(f"(document.body && document.body.innerText || '').slice(-{tail})")
    return (txt or "").replace("\n", " | ")[:400]


async def verify_send_took(pg, sleep=asyncio.sleep, tries=6, wait=3):
    """Prove the send button actually submitted — the composer must drain.

    Why: the 2026-12-08 E1-11 pilot logged "send: sent" and then polled 420s
    for a video that would never come — the click hit a disabled button on the
    signed-out session and the prompt stayed sitting in the composer. A silent
    no-op. This turns it into a loud, accurate failure in seconds: after the
    click the composer text must drop to empty (or the composer node must
    disappear entirely). Returns True when the send visibly took.
    """
    for _ in range(tries):
        await sleep(wait)
        st = await pg.js("""(() => {
          const c = document.querySelector('[contenteditable=true]');
          return JSON.stringify({composer_len: c ? (c.innerText || '').trim().length : -1});
        })()""")
        d = json.loads(st or "{}")
        if d.get("composer_len") in (0, -1):  # drained, or composer gone
            return True
    return False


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
            node_ids = await materialize_upload_inputs(pg)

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
            if sent != "sent":
                raise RuntimeError(
                    f"no send button — prompt NOT submitted; page tail: {await page_diag(pg)}")
            # Fail fast when the click was a no-op (a disabled button on a
            # signed-out session leaves the prompt in the composer) — don't
            # burn GEN_TIMEOUT_S polling for a video that cannot exist.
            if not await verify_send_took(pg):
                raise RuntimeError(
                    "send did not take — composer still holds the prompt (signed out?); "
                    f"page tail: {await page_diag(pg)}")
            print("  send verified: composer drained")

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
                    raise RuntimeError(
                        f"generation failed (UI error text present); page tail: {await page_diag(pg)}")
            else:
                raise RuntimeError(
                    f"generation timed out after {GEN_TIMEOUT_S}s; page tail: {await page_diag(pg)}")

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
            try:
                shutil.move(str(src), str(dst))
            except OSError as e:
                # Windows AV scanners briefly lock fresh downloads; keep polling
                # (the loop retries) rather than failing an otherwise-good clip.
                print(f"  move retry ({e.__class__.__name__})")
                continue
            print(f"  saved -> {dst.relative_to(REPO_ROOT)} ({dst.stat().st_size} bytes)")
            # Provider labelling is machine-checked (gen_driver.py): record the
            # true generator at file time so "never label non-Gemini as Gemini"
            # does not depend on anyone remembering to write it down.
            import gen_driver
            gen_driver.write_clip_meta(episode, clip_id, "gemini-video",
                                       note="written by gemini_generate download")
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
        try:
            lo, hi = (int(x) for x in a.batch.split("-"))
        except ValueError:
            # covers both bad digits and wrong arity (split must yield exactly 2)
            ap.error(f"--batch must look like 11-18, got {a.batch!r}")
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
