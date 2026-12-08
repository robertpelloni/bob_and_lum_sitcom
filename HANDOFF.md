# HANDOFF — Bob & Lum Sitcom (Session State & Autopilot Summary)

_Updated 2026-12-07 — v1.7.8 (repo-maintenance release: corpus restore, dashboard E2E audit + fixes, queued `catalog.db` drop executed). Supersedes the 2026-11-19 handoff._

## Current state (verified this session)
- Canonical scripts: `sitcom_final_s1.md` (12 episodes, 51 prompts) + `sitcom_final_s2.md` (8+6, 51 prompts) — 102 canonical Kling prompts, validated 102/102 with camera/lighting cues. Historical set: 177 prompts (20 weak left intentionally untouched).
- Corpus: 247 sessions, `CONVERSATION_SCRIPT_COMPLETE.txt` byte-identical to parity twin `sitcom script.txt` (6,163,756 bytes each, sha12 `c719b1dbd333`). 108 restored transcripts sit unfolded in `transcribeme/`.
- Dashboard: FROZEN (v1.7.7 decision stands). This session it passed a full Edge-CDP E2E audit — every API endpoint exercised, UI sweep driven in a real browser tab — 0 console/exception/network findings after the fixes below. `tests/cdp_audit.py` is the reusable harness (opens its own tab on `:9222`, closes only that tab).
- `transcribeme/catalog.db`: the queued v1.7.7 drop is DONE — `published_mcp_servers` / `links_backlog` / `published_skills` gone, VACUUMed, re-indexed, verified `kling_prompts` = 102, `kling_prompts_historical` = 177 before pushing the binary DB. Pre-drop copy: `archive/catalog.db.pre-drop-20261207`.

## What this session fixed (v1.7.8)
1. `CONVERSATION_SCRIPT_COMPLETE.txt` had gone missing from the working tree outside git (accidental, not a decision — dashboard corpus search + parity check both read it). Restored from git.
2. Dashboard audit findings: `/favicon.ico` 404 (only console error; now an inline SVG favicon), `log_message` signature mismatch vs `BaseHTTPRequestHandler` (pyright blocker), and unhardened corpus reads in `sha12`/search that could 500 a request on transient file errors. All fixed; audit now returns 0 findings; 9/9 tests pass.
3. Repo hygiene: HEAD had been left detached at `e745e74` (4 commits behind `main`); moved back to `main`. Both remote feature branches (`backup/wip-leader-sync-20261107`, `jules-12770174946235540910-6ac5fcac`) were checked and are fully merged — nothing unique to reconcile.

## The real blockers (unchanged except the calendar)
1. **Gemini/Veo access window ended Dec 3, 2026.** The generator of record may be gone. E1-11..E1-18 (8 clips) and all of S1E2 are ungenerated. This needs Robert: renew/replace the provider or approve a fallback (labelling rule stands — never label non-Gemini output as Gemini). Nothing repo-side unblocks this.
2. **Downloads/assembly gate.** No clip file has ever reached the workspace (device-Chrome downloads land on Robert's PC). Until downloads are capturable (cloud-browser route was being tested Nov 27), there is no assembly and no frame-level QC. Assembly recipe the moment it opens: title card + clips in shot-list order, ffmpeg concat, duration/stream verification, boundary frame checks.
3. **Tray icon** has never been visually confirmed on a human's desktop (process verified BelowNormal; `Dashboard Status` menu ships).

## Standing decisions (do not relitigate)
- Dashboard/tray FROZEN — bug fixes only. Parity twin `sitcom script.txt` KEPT. Corpus fold FROZEN at 247 sessions (no partial fold of the 33 text-assignable files; diarization not approved). Older DARK/full-series scripts stay historical, never aligned to canon. No purchases, no contacting other people.

## Next (in order)
1. **Robert:** decide the video provider path now that the Gemini window closed (renew, or name a fallback generator) — everything in production is gated on this.
2. **Robert:** copy the rendered clips out of Downloads (or green-light the cloud-browser download route) so assembly can start for S1E1.
3. Human: open http://127.0.0.1:8765 once and confirm the tray icon renders (only never-verified surface left).

## Session log — 2026-12-07 (v1.7.8, autopilot maintenance pass)
- Edge CDP `:9222` audit done locally via the new `tests/cdp_audit.py` harness (own tab only) + full API sweep; Muse.ai coordination was dispatched to the fleet cross-agent thread (`muse.ai/thread/1dd29ff2…`, "Chat — Bobbi" — verified it's the shared multi-project coordination lane) with the multi-model consensus request (`muse-wonder-1.0`, Dec 7 ~8:21 PM). **CLOSED UNANSWERED Dec 8 ~12:55 AM** after two follow-ups (nudge ~11:20 PM + final check): full-thread scans found no reply — Muse's capacity all evening went to other lanes (unitedbeats audits, password cards, Bobfilez consensus). The four steering questions (frozen-dashboard judgment, roadmap scope rebalance, production-gate root-cause verdict, P1/P2/P3 prioritization) remain OPEN for Robert; if a Muse reply ever lands in that thread, fold it into ROADMAP/TODO retroactively.
- `build.ps1` runs clean end-to-end on this tree: py_compile all scripts, corpus integrity, canon lint, 9/9 unit tests, stats, re-index (102+177), WordPress HTML rebuild (7,771,697 bytes).
- No submodules in this repo; both remote feature branches already merged (nothing to reconcile); upstream parent = origin only.

## v1.7.9 addendum (2026-12-07, later same day) — tray hover bug
Robert sighted the tray icon (first human sighting) but it vanished on hover. Root cause: healthy icons survive hover (proven by automated hover test), so his was a GHOST of a dead tray process — Windows culls ghosts only on hover. Two real defects fixed: (1) `start_tray_hidden.ps1`/`start_dashboard_hidden.ps1` died silently whenever the environment carried both `Home` and `HOME` (Start-Process dictionary crash, swallowed by SilentlyContinue); (2) `tray_runner.py` had zero crash forensics — now writes fatals to `tray.log`, guards double-starts with `tray.pid`, and `start_tray_hidden.vbs` launches the tray console-independent (pythonw, detached) so closing a terminal can't kill it. Verified end-to-end: launcher spawn from the hostile env, icon present, survives hover, single-instance holds. If the icon ever vanishes on hover again: the tray died — check `tray.log` and relaunch via `start_tray_hidden.vbs`.

## v1.8.0 addendum (2026-12-07, evening) — clips recovered, first assembly
Robert greenlit cloud-browser downloads + moving files from Downloads. All 10 rendered clips (E1-01..E1-10) were recovered from their Gemini chats via Edge CDP into `production/S1E1/clips/` and verified (10.03s/720p each, likeness and scene match against the shot list). First assembly built: `production/S1E1/assembled/S1E1_partial_E1-00-E1-10.mp4` (title card + 10 clips, exactly 104.27s, decode-clean). Gemini's Create video tool is enabled again in his session. Remaining: generate E1-11..E1-18 (8 clips, fresh chat per clip + 4 refs), then final assembly (drop the partial in). Downloads/assembly gate: CLOSED. Clips and assembly are git-tracked (binaries-in-repo convention).

## v1.8.x addendum (2026-12-07, night) — generation harness built; auth blocker
Built `production/gemini_generate.py` (Edge CDP automation of the Nov 22 recipe: fresh chat, 4 refs, verbatim prompt, Create video, download, auto-file). Every stage proven except completion of a full generation: refs attach via direct `input[type=file]` feeding (chooser interception never fires in this Edge; inputs appear only after a REAL mouse click on Upload files — element.click() is insufficient), tool select + send work, download harvest works (it's what recovered E1-01..E1-10). Mid-batch the Google session dropped to signed-out (verified stable) — the E1-11 attempt during the transition produced nothing capturable. NEXT: Robert re-signs into gemini.google.com in Edge, then `python production/gemini_generate.py --batch 11-18`, verify each clip, rebuild the assembly (full 18), boundary QC. Watch for the daily video quota wall (~12/day observed Nov 22) — the harness reports per-clip failures and keeps going.
