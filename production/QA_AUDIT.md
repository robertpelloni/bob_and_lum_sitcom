# QA Audit — Bob & Lum Sitcom (2026-12-08)

Dual-agent E2E audit deliverable (Phase 5). Two probe surfaces: **Local HTTP + agent-browser (Chromium)** — completed this pass; **Edge CDP :9222 + Muse.ai** — BLOCKED (see below). Target surface for this project = the unified dashboard (`http://127.0.0.1:8765`) and the production pipeline CLIs.

## Coverage matrix

| Route / tool / function | Local HTTP | agent-browser UI | Edge CDP :9222 | Muse.ai internal |
|---|---|---|---|---|
| `/` dashboard shell | PASS (200, 23KB) | PASS (all 8 nav sections render) | BLOCKED | BLOCKED |
| `/api/status` | PASS (0.14s warm) | PASS (metrics paint) | BLOCKED | BLOCKED |
| `/api/files` | PASS (22 rows) | PASS (22 file rows) | BLOCKED | BLOCKED |
| `/api/log` | PASS | PASS (System section) | BLOCKED | BLOCKED |
| `/api/prompts` canonical (102) | PASS (55KB) | PASS (102 cards) | BLOCKED | BLOCKED |
| `/api/prompts?source=historical` (177) | PASS (135KB) | PASS (source toggle) | BLOCKED | BLOCKED |
| `/api/screenplay` S1 / S2 | PASS (59KB / 54KB) | PASS (doc viewer) | BLOCKED | BLOCKED |
| `/api/doc` allowlist (21 docs) | PASS (all 200) | PASS (ROADMAP load verified) | BLOCKED | BLOCKED |
| `/api/doc` traversal attempts | PASS (404 x4: `../../`, URL-encoded, `/etc/passwd`, non-allowlisted file) | n/a | BLOCKED | BLOCKED |
| `/api/search` normal + pagination | PASS ("lum" 18,653 hits / "bob" 26,830) | PASS (1-50 -> 51-100 via pageSearch) | BLOCKED | BLOCKED |
| `/api/search` edge states | PASS (empty q, negative offset, huge offset, `<script>` query — all 200, sane payloads) | PASS | BLOCKED | BLOCKED |
| unknown route / unknown doc | PASS (404 both) | — | BLOCKED | BLOCKED |
| POST `/api/check` | PASS (200, 9.2s, exit 0) | — | BLOCKED | BLOCKED |
| POST `/api/stats` | PASS (200, 4.4s) | — | BLOCKED | BLOCKED |
| POST `/api/validate-prompts` | PASS (200, 1.2s) | — | BLOCKED | BLOCKED |
| POST `/api/canon-lint` | PASS (200, 0.7s) | PASS (button -> action-log "Canon lint - OK (exit 0)") | BLOCKED | BLOCKED |
| Prompts keyword filter | — | PASS ("pirate ship" -> 1 card; impossible term -> "No prompts match.") | BLOCKED | BLOCKED |
| Prompts season filter | — | PASS (Season 1 -> 51 cards; `all` -> 102) | BLOCKED | BLOCKED |
| Browser console / page errors | — | **PASS: zero console errors, zero uncaught exceptions** across the entire sweep | BLOCKED | BLOCKED |

## Console & runtime errors
None. The agent-browser sweep (page load, doc load, filters, search + pagination, pipeline action) produced zero `console` entries and zero `errors` entries.

## Network / API failures
None locally. Latency normal post-v1.8.8 (threaded server): `/api/status` 0.14s, search ~1s on the 6MB corpus, POST actions 0.7-9.2s (subprocess-bound, as designed).

## Functional defects found
- **v1.8.8 (fixed, committed `a07a843`)**: head-of-line request queueing — serial `TCPServer` + multi-second handlers = 23.8s first-hit `/api/status`, 3.14s burst wall. Fixed with `ThreadingServer`; same burst now 0.99s.
- **Probe-methodology note (not a product bug)**: the prompts season `<select>` contract is `all|1|2`; a probe setting `value=''` matches no option and legitimately renders the "No prompts match." empty state. Verified against `filterPrompts()` source before concluding anything.

## Phase 1 live results (2026-12-08, CDP :9222 came up mid-session)
- **Endpoint**: `http://127.0.0.1:9222` — Edg/158.0.4370.61, protocol 1.3. `/json/list`: 5 targets (3 pages: Muse.ai tab + 2 about:blank).
- **Muse.ai tab**: the live tab is the LOGGED-OUT landing page ("Log in or create an account") — no composer, no thread. Phase 4 dispatch is blocked on Muse sign-in (owner action); per the audit's own rule, no message was sent to an unverified/nonexistent thread.
- **Gemini**: composer materializes at ~8s but the chrome shows "Sign in" — the session is signed out. A full E1-11 pilot was run anyway to measure the real failure point (below).
- **E1-11 pilot (first live validation of the v1.8.10/1.8.11 hardened harness)**: the upload-attach ladder worked **on attempt 0** ("Files" row clicked, 4 refs attached via input node, imgs=7), tools menu opened, "Create video" mode selected, send button clicked — then **generation timed out after 420s**. **ROOT CAUSE FOUND the next cycle**: the send click was a SILENT NO-OP — the prompt was still sitting in the composer (found via DOM ancestry probe: text lives in `RICH-TEXTAREA .ql-editor`, zero sent-message bubbles, zero videos), because the session is signed out and the send button was effectively disabled. The harness had logged "sent" optimistically and then polled 420s for a video that could not exist. **Fix shipped in v1.8.16**: `verify_send_took()` proves the composer drains after the click (fail-fast in seconds instead of 420s), `no send button` now raises immediately, and timeout/error paths carry the page tail (`page_diag`). The pre-submit pipeline remains live-validated; submission requires a signed-in Gemini session.
- **STT benchmark (REAL numbers replacing the retracted ones)**: `py -3.12 production/bench_whisper.py --episode S1E1` with base.en — **corpus WER 0.000 (0/184 tokens wrong)** across the 9 dialogue clips. Verified raw: the clips' audio is a clean read of the exact shotlist lines and the gate's normalizer (speaker labels, numerals, punctuation) makes them exact matches. E1-01 is `kind: visual` (empty dialogue) and is correctly excluded from the gate and the bench. Conclusion: base.en is sufficient; the model-upgrade question is answered.

## Post-submit gate — confirmed root cause (2026-12-08, pilot #2)
- With Gemini signed in, the reran E1-11 pilot printed **"send verified: composer drained"** (v1.8.16 check passed: the prompt rendered as a real message bubble) and then **timed out again at 420s with zero model response**. DOM forensics after the timeout: no `<video>`, no error card, no spinner — the conversation goes prompt -> footer. The page carries a `Sign in` affordance and an **`app-upsell-banner`** element (empty-texted). Conclusion with evidence: the submission is accepted and rendered locally, but video generation is **gated at the provider layer** — consistent with the Veo access window closing Dec 3 and/or video generation requiring the signed-in/advanced tier. The harness is no longer the suspect; every pre-submit stage is live-validated and fail-fast.
- Owner actions that unblock generation: a genuinely signed-in Gemini session with video-generation entitlement (renew Veo/provider or the tier that carries it). Then `python production/gen_queue.py --run`.

## Edge CDP half — dashboard sweep (Phase 2/3, local target)
- Attached to Edge :9222 and drove the dashboard UI in a real page: all **8 sections render** (`sec-overview`, `sec-read`, `sec-prompts`, `sec-corpus`, `sec-files`, `sec-pipeline`, `sec-canon`, `sec-system`), title correct, `GET /api/status` 200, search `q=bob` returns 26,830 hits, prompts 102 canonical + 177 historical. No console errors captured during the interactive probe. Combined with `qa_routes.py`'s 43-probe matrix (40 PASS / 3 SKIP-by-design), the local column of the Phase 5 coverage matrix is complete; the Muse.ai column remains blocked on Muse sign-in.

## Edge CDP half — toolized (v1.8.17)
- `production/qa_cdp_sweep.py` now produces the "Local Edge CDP" column mechanically: telemetry listeners (Runtime/Log/Network/Page) attached before navigation, console errors + uncaught exceptions + failed requests/4xx/5xx classified, all 8 dashboard sections + 12 in-page route fetches verified. Latest live run: **8/8 sections, 12/12 routes, 0 console findings, 0 protocol noise** (2 WARN rows = the deliberate 404-edge probe, correctly caught by the Network listener). Route drift: none.

## Prioritized fix plan (Phase 5 deliverable)

**P0 — blockers**
- Edge CDP `:9222` dead (flag on the cmdline, no listener — Chrome 136+ default-profile restriction). Owner action: double-click `start_edge_cdp.vbs`. Blocks generation, the Muse.ai dispatch, and the Edge half of this audit. *(Nothing repo-side can fix it — it is a browser-launch configuration on the user's desktop.)*

**P1 — functional bugs (both found and fixed this session)**
- Dashboard head-of-line request queueing: serial `TCPServer` + multi-second handlers = 23.8s first-hit `/api/status`, 3.14s burst wall. Fixed by `ThreadingServer` (commit `a07a843`); same burst 0.99s. Pinned by `ConcurrencyTests`.
- `gemini_generate.py` upload ladder: extracted ladder had a missing `return` (would TypeError on first live run) — caught by the new contract tests before any Gemini chat was burned (commit `eb9fdec`). Also hardened `json.loads` on eval results and `nodeIds` normalization.

**P2 — polish / open items**
- Tray menu items have never been human-sighted (handlers code-reviewed; pixels unverified). One right-click confirms.
- E1-01 needs a re-render (wrong Lum likeness discovered during clip recovery) — creative/QC item queued behind the P0.
- Open creative call: caption wording "(beat)" vs "(dead silence)".

## Blocked halves (need one human action)
- **Edge CDP :9222**: the target Edge runs `--remote-debugging-port=9222 --restore-last-session` WITHOUT the explicit `--user-data-dir` Chrome 136+ requires — flag present, nothing listening. One double-click of `start_edge_cdp.vbs` fixes it (~10s, tabs restore). Until then: Phase 1 attach, Phase 2 browser sweep via Edge, Phase 3 cloud-interface checks in the signed-in Gemini session, and Phase 4 Muse.ai coordination cannot run.
- **Muse.ai dispatch** (Phase 4) and the multi-model consensus request both ride on :9222 as well.
