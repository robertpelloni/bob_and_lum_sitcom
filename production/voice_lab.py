#!/usr/bin/env python3
"""Voice Lab (voice_lab.py) — v1.8.21.

Why this exists: Phase 4's audio pass needs TTS voices for BOB and LUM, and the
voice choice is Robert's creative call ("open creative call: funny TTS
voices"). The decision-ready pattern that worked for the caption call is to
put SAMPLES in front of him instead of asking an abstract question — so this
tool renders every candidate voice reading real canon dialogue and packages
the results as a one-page listen-and-pick sheet.

The voice DIRECTION is not invented here: it comes from the shotlist canon
(E1-01 prompt column):
    BOB (43): "fast Detroit-tinged voice, manic energy"
    LUM (44): "dry deadpan delivery, low calm voice"
so each candidate is rendered twice — once with a BOB preset (faster, slightly
higher) and once with a LUM preset (slower, lower). The per-voice character
casing is the whole point: the same voice can sound manic or deadpan.

Engine: edge-tts (Microsoft neural voices — the good stuff, already installed).
The default synth is async under the hood but exposed sync here so the tool and
its tests share one simple injectable seam.

Usage:
    python production/voice_lab.py                    # render all samples
    python production/voice_lab.py --voices Guy,Davis # subset while iterating
    -> production/voice_lab/samples/<voice>__<CHAR>.wav
       production/voice_lab/manifest.json
       production/voice_lab/index.html   (open this to listen and pick)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = REPO_ROOT / "production" / "voice_lab"
SAMPLES_DIR = OUT_DIR / "samples"

# Curated en-US male neural voices with comic range. This is a deliberately
# small shortlist — a wall of 40 voices makes the creative call harder, not
# easier. Add here only if Robert asks for more options.
CANDIDATES = [
    "en-US-GuyNeural",
    "en-US-DavisNeural",
    "en-US-JasonNeural",
    "en-US-TonyNeural",
    "en-US-AndrewNeural",
    "en-US-BrianNeural",
    "en-US-ChristopherNeural",
    # Alternates (v1.8.21): Davis/Jason/Tony were service-refused from this
    # network in the first live run (edge-tts close code 1007 on turn.start,
    # consistent across retries) — kept in the list so their error rows stay
    # visible, plus three alternates so Robert still has a full shortlist.
    "en-US-RogerNeural",
    "en-US-EricNeural",
    "en-US-JacobNeural",
]

# Canon dialogue (shotlist S1E1, `dialogue` column): two short lines per
# character cover both registers — one dry setup, one payoff.
LINES = {
    "BOB": [
        "This is my dinner.",
        "That's not a bug. That's a heartbeat.",
    ],
    "LUM": [
        "That's worse. That's the official wrong answer.",
        "The pizza is the credits.",
    ],
}

# Canon-driven delivery presets (edge-tts rate/pitch syntax):
# BOB = fast + manic (rate up, pitch up a touch); LUM = low + calm (rate down,
# pitch down). These are starting points for Robert's ear, not final direction.
PRESETS = {
    "BOB": {"rate": "+12%", "pitch": "+2Hz"},
    "LUM": {"rate": "-8%", "pitch": "-4Hz"},
}

CANON = {
    "BOB": "fast Detroit-tinged voice, manic energy (shotlist canon)",
    "LUM": "dry deadpan delivery, low calm voice (shotlist canon)",
}


def safe_name(voice: str) -> str:
    """'en-US-GuyNeural' -> 'en-us-guyneural' (filesystem-safe, stable)."""
    return re.sub(r"[^a-z0-9]+", "-", voice.lower()).strip("-")


def short_name(voice: str) -> str:
    """'en-US-DavisNeural' -> 'davis' — how a human names the voice.

    The --voices filter must accept this form (first live run taught that:
    asking for 'Davis' matched nothing and the CLI exited 2).
    """
    tail = voice.split("-")[-1]
    return re.sub(r"neural$", "", tail, flags=re.I).lower()


def pick_candidates(candidates: list, wanted: str) -> list:
    """Filter candidates by a comma list of short names / full names.

    A token matches when it equals the short name ('davis'), the full voice
    name, or the safe_name — case-insensitively, any of the spellings a human
    would type from the manifest.
    """
    tokens = {t.strip().lower() for t in wanted.split(",") if t.strip()}
    return [v for v in candidates
            if short_name(v) in tokens or v.lower() in tokens
            or safe_name(v) in tokens]


def sample_rows(candidates: list, lines: dict, presets: dict) -> list:
    """The full render plan: one row per (voice, character) WAV.

    Keeping this pure means the layout is unit-testable without any network
    or audio — the same contract-tests-first convention as the rest of the
    production tools.
    """
    rows = []
    for voice in candidates:
        for char, texts in lines.items():
            rows.append({
                "voice": voice,
                "character": char,
                "file": f"{safe_name(voice)}__{char.lower()}.wav",
                "rate": presets[char]["rate"],
                "pitch": presets[char]["pitch"],
                "lines": list(texts),
            })
    return rows


def default_synth(text: str, voice: str, rate: str, pitch: str,
                  out_path: Path) -> None:
    """One edge-tts render. Sync wrapper around the async client."""
    import edge_tts

    async def _run():
        await edge_tts.Communicate(text, voice, rate=rate,
                                   pitch=pitch).save(str(out_path))

    asyncio.run(_run())


def render(rows: list, synth=default_synth) -> list:
    """Render every row to samples/<file>; one WAV per row (its lines joined).

    A row failure must not sink the batch: the manifest records per-row status
    so a single flaky voice is visible instead of silently missing (the same
    fail-visible discipline as the dialogue gate).
    """
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    for row in rows:
        target = SAMPLES_DIR / row["file"]
        try:
            synth("\n".join(row["lines"]), row["voice"], row["rate"],
                  row["pitch"], target)
            row["status"] = "ok" if target.exists() else "missing-output"
        except Exception as exc:  # noqa: BLE001 — record, don't sink the batch
            row["status"] = f"error: {exc}"
    return rows


def render_html(rows: list) -> str:
    """The listen-and-pick page: grouped by character, canon note on each."""
    blocks = []
    for char in LINES:
        char_rows = [r for r in rows if r["character"] == char]
        players = "\n".join(
            f'<div class="row"><code>{r["voice"]}</code> '
            f'<span class="preset">{r["rate"]} / {r["pitch"]}</span> '
            f'<audio controls preload="none" src="samples/{r["file"]}"></audio> '
            f'<span class="status">{r.get("status", "")}</span></div>'
            for r in char_rows)
        blocks.append(
            f'<section><h2>{char} — <small>{CANON[char]}</small></h2>\n'
            f'<p>Lines: {" / ".join(f"&ldquo;{t}&rdquo;" for t in LINES[char])}</p>\n'
            f'{players}\n</section>')
    return f"""<!doctype html>
<meta charset="utf-8">
<title>Bob &amp; Lum — Voice Lab</title>
<style>
 body {{ font-family: system-ui, sans-serif; background: #1b1b22; color: #e8e8ee;
        max-width: 60rem; margin: 2rem auto; padding: 0 1rem; }}
 h2 small {{ color: #9a9ab0; font-weight: normal; }}
 .row {{ display: flex; gap: .75rem; align-items: center; margin: .4rem 0; }}
 .preset {{ color: #8fd3ff; font-size: .85rem; min-width: 9rem; }}
 .status {{ color: #ffcf6e; font-size: .8rem; }}
</style>
<h1>Bob &amp; Lum — Voice Lab</h1>
<p>Pick the voice per character. Same voice, different preset per character —
the preset is where &ldquo;manic&rdquo; vs &ldquo;deadpan&rdquo; lives.</p>
{chr(10).join(blocks)}
"""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Render TTS voice samples for the cast")
    ap.add_argument("--voices", help="comma-separated shortlist, e.g. Guy,Davis")
    args = ap.parse_args(argv)

    candidates = CANDIDATES
    if args.voices:
        candidates = pick_candidates(CANDIDATES, args.voices)
        if not candidates:
            print("no candidates matched --voices")
            return 2

    rows = render(sample_rows(candidates, LINES, PRESETS))
    manifest = {"canon": CANON, "presets": PRESETS, "samples": rows}
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8")
    (OUT_DIR / "index.html").write_text(render_html(rows), encoding="utf-8")

    ok = sum(1 for r in rows if r["status"] == "ok")
    for r in rows:
        print(f"{r['status']:14} {r['file']}")
    print(f"voice lab: {ok}/{len(rows)} rendered -> {OUT_DIR / 'index.html'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
