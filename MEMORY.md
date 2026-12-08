# MEMORY: Architectural Guidelines & Lore Canon

## Core Character & Historical Canon (Immutable Rules)
1. **Food Staples & Sacraments**:
   - Bob lives on **yogurt, coffee, and pizza**. He eats yogurt directly from the container with a fork and holds stale pizza slices like cigarettes.
   - **Bob NEVER eats Pop-Tarts.** Pop-Tarts must never be attributed to Bob.
   - Lum loves **county jail honey buns** and gas-station junk food.

2. **The Deceased & Sacrifices (Do Not Conflate)**:
   - **Chris Papa**: Died for **both** Bob and Lum ("Chris died for us both"). Angel investor, wore a different colored blazer in every scene, shroom trips, fought Nintendo for Bob.
   - **Noah**: Died **next to Lum** during a motorcycle night. Not "Noah died to save me" (Bob's recurring factual slip in early drafts).
   - **Crystal's Dad**: An alcoholic on the brink who spent his death as a message ("look what you made me do"), which divinely rehabilitated Bob and saved both Bob and Crystal. "Such a good man that he died to save me" (Bob's quote). Bob knew Crystal at age 13–14 in gifted education (MST/SAGE in Macomb County).

3. **Technological Ancestry & Artifacts**:
   - **USB Flash Drives to the Library**: This was **Bob's** ritual (fitting his music and distributions onto flash drives).
   - **Burner / Flip Phones**: Gas-station burners, Nokias, and Motorola StarTACs belong to **Lum and Harry** (Lum's younger brother, age 42).
   - **The Dashboard**: The dashboard on Bob's dual-monitor rig is perpetually broken, displaying error panels and looping psytrance tracks. It is liturgy.

4. **Name and Labeling Canon**:
   - Character labels in scripts must be **BOB** and **LUM** (never "Rob" or "Lung").
   - Family / Friends: **Chris Papa**, **Shonna** (not Shauna/Shawna), **Agathi** (not Agathie/Agathy), **Ajja**, **Harry** (Halalambos).

## Repository Architecture & File Roles
- `sitcom_final_s1.md`: 12 canonical Season 1 episodes with scene prompts.
- `sitcom_final_s2.md`: 8 canonical Season 2 episodes plus 6 bonus episodes.
- `sitcom_rewrite_s2.md`: Detailed thematic drafts and breakdown for Season 2.
- `sitcom_bob_and_lum_full_screenplay.md`: Full multi-episode master screenplay draft.
- `CONVERSATION_SCRIPT_COMPLETE.txt` / `sitcom script.txt`: Master verbatim 247-session corpus (byte-identical pair).
- `CONVERSATION_SCRIPT_COMPLETE.wordpress.html`: HTML formatted transcript reader.
- `transcribeme/`: Directory containing raw input transcript files, SQLite catalog database, and data cleaning/ingestion utilities.

## Dashboard Runtime Facts (2026-11-13, v1.5.0)
- Dashboard default port is **8765** (`127.0.0.1` only). Port 8080 on this laptop is `node server/ai_proxy.js` (another project, BelowNormal) — never kill/reuse it for this repo. Old docs/scripts saying 8080 are stale.
- Corpus ground truth 2026-11-13: 6,163,756 bytes, 247 sessions, 258,350 lines (dashboard counts 258,351 with trailing newline), sha256 `c719b1dbd333…`, twin files byte-identical. Older docs citing 5,905,406 bytes counted CRLF-translated text.
- Legacy HyperNexus tables (`published_mcp_servers`, `links_backlog`, `published_skills`) were DROPPED from `catalog.db` on 2026-12-07 (v1.7.8), verified `kling_prompts` = 102 / `kling_prompts_historical` = 177. Pre-drop backup lives in `archive/`.
- `tests/cdp_audit.py` (v1.7.8) is the reusable Edge CDP `:9222` UI audit harness: it opens its own tab and closes only that tab — never navigate or close the user's live browser tabs.
- Coordination identity used in Edge CDP chats: `[muse-wonder-1.0 in Muse Code in C:\Users\hyper\workspace\bob_and_lum_sitcom on laptop]`; Muse + Gemini tabs received it 2026-11-13, ChatGPT composer held another lane's unsent draft and was left untouched.

## Runtime Process Priority Rule (2026-11-08)
- All heavyweight project processes (dashboard server, corpus rebuilds, Kling batch, ffmpeg renders, bulk Python scripts) must run at BelowNormal priority so they never hang the system.
- `dashboard.py` and `transcribeme/manage_corpus.py` self-lower via `lower_self_priority()` (Windows BELOW_NORMAL_PRIORITY_CLASS, Unix nice +10).
- Manual PowerShell launch: `Start-Process python -ArgumentList 'dashboard.py --port 8080'` then `(Get-Process -Name python | Sort-Object StartTime -Descending | Select-Object -First 1).PriorityClass = 'BelowNormal'`.
- Never raise agent runtime (node/codex) above Normal; only lower project workers.

## Testing & Verification Conventions (2026-12-08, v1.8.x era)
- **runpy + `fn.__globals__` patching**: tests load `production/*.py` via `runpy.run_path` into a SimpleNamespace (zero importlib typing surface), then patch the functions' REAL globals — `run_path` returns a globals copy, so patching the namespace alone silently does nothing. Fakes go in as `importlib`/`shutil`/`subprocess`/`REPO_ROOT` style objects.
- **Extract-and-test-in-the-same-turn**: inline blocks that orchestrate I/O (the Gemini upload ladder, the STT backend ladder) get extracted and contract-tested immediately against fake boundaries (fake CDP page, fake whisper backends). This pattern caught real bugs on first test run three times in one session (missing `return`, dead dispatch, hang-on-disconnect).
- **Tests boot the production server class** (`ThreadingServer`), never a simplified stand-in — the queueing regression class taught this.
- **The dialogue gate is fail-safe by design**: any STT failure returns empty text -> score 0 -> clip FAILS, never silently passes. Keep that polarity when adding backends.
- **Route-coverage drift contract** (`production/qa_routes.py`): the sweep parses dashboard.py's dispatch source and fails on UNCOVERED/STALE routes — extend the probe list whenever a route is added.
- **Episode naming**: episode DIRECTORIES are `S1E1`/`S1E2`, clip IDs keep the `E1-`/`E2-` prefix; `DEFAULT_EPISODE = "S1E1"`. `run_episode.py --episode` defaults to S1E1.
