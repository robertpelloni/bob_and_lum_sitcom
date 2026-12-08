#!/usr/bin/env python3
"""gen_queue.py — generation queue inventory + driver for missing clips.

Why this exists (and an honest correction): the 2026-12-08 status reports
referenced a "run_bundle.py 27-clip queue" that was NEVER BUILT — no such file
ever existed in this repo. The real pipeline driver has always been
`run_episode.py --from-stage generate`. This tool is the piece that was actually
missing: a truthful inventory of what exists vs what the queue still owes, with
the drive-through delegated to the ONE orchestrator (no duplicated dispatch
logic — run_episode owns generation, this owns visibility).

Subcommands:
  list (default)   per-episode inventory: present clips (with sizes), missing
                   non-title clips, title cards counted separately.
  --run            drive every missing clip through run_episode.py's GENERATE
                   stage (which itself preflights CDP :9222 and exits 2 when
                   the browser bridge is down — the same contract run_episode
                   tests pin).

Title cards (E1-00/E2-00) have no video to generate in the batch sense — they
are excluded from "missing" but shown, so the count never hides them.

Usage:
  python production/gen_queue.py                      # both episodes
  python production/gen_queue.py --episode S1E1
  python production/gen_queue.py --episode S1E1 --run
"""
import argparse
import csv
import io
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def inventory(episode):
    """Classify every shotlist row for one episode.

    Returns {"episode", "present": [(clip_id, bytes)], "missing": [clip_id],
             "title_cards": [clip_id]}. Reads the shotlist as the source of
    truth (never a hardcoded clip list — the v1.8.6 routing lesson) and checks
    clips/ for the .mp4. A zero-byte .mp4 counts as MISSING: a truncated
    download that would poison assembly must never read as present.
    """
    shotlist = REPO_ROOT / "production" / episode / "shotlist.csv"
    if not shotlist.exists():
        raise SystemExit(f"no shotlist at {shotlist}")
    rows = list(csv.reader(io.StringIO(shotlist.read_text(encoding="utf-8"))))
    hdr, body = rows[0], [r for r in rows[1:] if r]

    clips_dir = REPO_ROOT / "production" / episode / "clips"
    present, missing, title_cards = [], [], []
    for r in body:
        d = dict(zip(hdr, r, strict=False))
        cid = d["clip_id"]
        if d["kind"] == "title card":
            title_cards.append(cid)
            continue
        mp4 = clips_dir / f"{cid}.mp4"
        if mp4.exists() and mp4.stat().st_size > 0:
            present.append((cid, mp4.stat().st_size))
        else:
            missing.append(cid)
    return {"episode": episode, "present": present,
            "missing": missing, "title_cards": title_cards}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--episode", action="append",
                    help="episode dir name (default: every episode with a shotlist)")
    ap.add_argument("--run", action="store_true",
                    help="drive missing clips through run_episode.py --from-stage generate")
    a = ap.parse_args(argv)

    episodes = a.episode or sorted(
        p.parent.name for p in (REPO_ROOT / "production").glob("*/shotlist.csv"))
    if not episodes:
        raise SystemExit("no episodes with a shotlist under production/")

    any_missing = False
    for ep in episodes:
        inv = inventory(ep)
        total = len(inv["present"]) + len(inv["missing"])
        print(f"{ep}: {len(inv['present'])}/{total} clips present "
              f"({len(inv['title_cards'])} title cards excluded from the queue)")
        for cid, size in inv["present"]:
            print(f"  ok      {cid}  {size / 1e6:.1f} MB")
        for cid in inv["missing"]:
            print(f"  MISSING {cid}")
        any_missing = any_missing or bool(inv["missing"])

    if not a.run:
        return 0
    if not any_missing:
        print("queue is clear — nothing to generate")
        return 0
    # Delegate to the ONE orchestrator: it owns preflight, per-clip dispatch,
    # QC gating and exit codes (0 done / 2 environment-blocked / 1 stage-fail).
    print("\ndriving run_episode.py --from-stage generate ...")
    r = subprocess.run([sys.executable, str(REPO_ROOT / "production" / "run_episode.py"),
                        "--from-stage", "generate"] +
                       (["--episode", a.episode[0]] if a.episode else []))
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
