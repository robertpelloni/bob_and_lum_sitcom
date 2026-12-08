# IDEAS: Creative Expansions & Technical R&D

## 1. Web-Based Consolidated Sitcom Dashboard
- Build a lightweight single-page application (Vue, React, or vanilla Web Components) running locally via a simple backend server or static bundle:
  - **Single Consolidated Page Layout**: Eliminate deep navigation hierarchies. Provide tabs or collapsible split panes:
    - *Screenplay Reader*: Full script presentation with character filters (Bob lines, Lum lines, action prompts).
    - *Prompt Laboratory*: Browse, edit, and batch-export Kling video generation prompts with parameter controls (aspect ratio, cfg scale, motion dynamics).
    - *Corpus Search Engine*: Instant full-text search across 5.9 million characters of conversations with speaker highlights.
    - *Media Gallery*: Map completed video and audio renders directly to corresponding scene cards.
- **Desktop System Tray Controller**:
  - Implement a tray icon using Python (`pystray` / Qt / Tauri) with options to:
    - Launch Dashboard in browser (`localhost:port`).
    - Monitor Kling generation queue.
    - Start / stop background transcription watchers.
    - Safely quit all backend processes.

## 2. Kling AI Video Generation Automation
- Create an automated prompt ingest script that parses `sitcom_final_s1.md` and `sitcom_final_s2.md` and extracts every `**SCENE PROMPT N: ...**` block.
- Feed prompts into an automated rendering queue via unofficial API or headless browser automation with auto-retry and video downloading.
- Store video metadata in `transcribeme/catalog.db` under a `kling_renders` table.

## 3. Detroit Dialect & Voice Cloning Alignment
- Extract clean audio clips from source recordings (`IMG_*.MOV`, `Audio_*.mp3`).
- Train custom voice models capturing Bob's rapid, breathless golden-retriever delivery and Lum's gravelly, slow-paced deadpan timing.
- Generate synchronized multi-character audio dialogue per episode to accompany video renders.

## 5. Aggressive next leaps (2026-11-13)
- **Kling render queue in-dashboard**: per-prompt Generate/status/download, `kling_renders` table, clip thumbnails on prompt cards (needs Kling account/API decision from owner).
- **Voice-cloned table reads**: ElevenLabs/local TTS Bob/Lum voices reading any episode in the viewer, export MP3 per episode.
- **Canon linter as a gate**: `build.ps1` fails on Pop-Tarts/Rob/Noah-conflation regressions across all cuts, not just finals.
- **Corpus → episode miner**: cluster 247 sessions by topic, propose S3 episode outlines with source line links.
- **Static export**: one-file offline HTML (screenplays + prompts + search index) for sharing without the server.

## 4. Comic Book / Storyboard Previsualization
- Convert Kling scene prompts into panel-by-panel comic / storyboard graphics using Flux or Midjourney for fast visual review before full video rendering.

## 6. Aggressive next leaps (2026-12-07, post-v1.7.8 maintenance pass)
- **Clip custody pipeline (kills the downloads gate for good)**: a tiny watched-folder agent that hashes and ingests any mp4 landing in Robert's Downloads matching the shot list naming, verifies duration/stream specs against `shotlist.csv`, and files it into `production/S1E1/` — so assembly never depends on a manual copy step. Alternatively: generate in a cloud browser whose downloads are capturable, and make that the default route.
- **Provider-agnostic generation harness**: the shot list is already structured (`shotlist.csv`); wrap generation behind a small driver interface (Gemini today, Kling/other tomorrow) so a provider swap is a config change, with per-provider labelling enforced in metadata so the "never label non-Gemini output as Gemini" rule is machine-checked, not remembered.
- **Automated assembly + boundary QC**: one command that concats title card + clips in shot-list order, then frame-checks every segment boundary and diffs durations against the CSV — the QC Robert currently does by eye.
- **Caption-verification replay**: the E1-05/E1-09 caption ambiguities are on record; a sidecar tool that plays each clip with the verbatim dialogue overlay would make caption QA a 30-second check per clip instead of a judgement call.
- **Speech-to-text acceptance gate**: transcribe each rendered clip locally and diff against the verbatim dialogue in the shot list; anything below a similarity threshold gets auto-flagged for regen. This is the single highest-value automation for the current phase.
