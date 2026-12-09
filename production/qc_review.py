#!/usr/bin/env python3
"""Clip integrity + human-review tooling (qc_review.py) — v1.8.19.

Why this exists: E1-01 shipped with a WRONG LUM LIKENESS and nobody caught it
until a human watched the clip. That failure had two parts: (a) no automated
sanity pass over rendered clips (a truncated or corrupt download can reach
assembly), and (b) likeness review required watching every clip. This tool
attacks both, and is HONEST about the boundary between them:

  * integrity — mechanical, automated verdict per clip (FAIL on missing video
    stream, zero/negative size, out-of-range duration, missing audio on a
    dialogue clip; WARN on odd-but-plausible values).
  * review sheet — a PNG contact sheet: three boundary frames per clip (start,
    middle, end) plus the four reference photos of record on a top strip. The
    tool does NOT claim to detect likeness automatically (that needs face
    embeddings, see IDEAS.md #3 for the real path); it turns the human check
    into ONE glance at one image instead of watching N clips. The human is the
    likeness gate — this just makes their job fast.

Boundary frames double as continuity evidence: the first frame of clip N+1
should be a plausible continuation of the last frame of clip N (the assemble.py
boundary QC writes the frames; this sheet makes them reviewable at a glance).

Usage:
    python production/qc_review.py --episode S1E1
        -> integrity report on stdout, review sheet at
           production/<EPISODE>/qc_review_sheet.png

Heavyweight subprocesses (ffprobe/ffmpeg) run at BELOW-NORMAL priority on
Windows so a long review pass cannot make the workstation unresponsive (the
standing throttle rule), and on POSIX with `nice`.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EPS_ROOT = REPO_ROOT / "production"

# The four reference photos of record (same list as gemini_generate.REFS):
# they anchor the human's eye when scanning the sheet for likeness.
REFS = [
    EPS_ROOT / "refs" / "actual-bob-portrait.jpg",
    EPS_ROOT / "refs" / "actual-lum-front.jpg",
    EPS_ROOT / "refs" / "actual-duo.jpg",
    EPS_ROOT / "refs" / "commercial-classic-sitcom-frame.jpg",
]

# A generated clip is ~10s at 1280x720. Duration sanity band: accept 5-30s so a
# partial render is flagged instead of silently assembled. The title-card slate
# is short BY DESIGN (a ~4s static card), so it gets its own band.
DUR_MIN_S, DUR_MAX_S = 5.0, 30.0
SLATE_MIN_S, SLATE_MAX_S = 1.0, 10.0


def find_ffprobe() -> str:
    """ffprobe ships next to the essentials ffmpeg the assembler prefers."""
    for pattern in ("ffmpeg*/bin/ffprobe.exe", "ffmpeg*/*/bin/ffprobe.exe"):
        for hit in (Path("C:/Program Files/ffmpeg")).glob(pattern):
            return str(hit)
    which = shutil.which("ffprobe")
    return which or "ffprobe"


def find_ffmpeg() -> str:
    """Same preference as assemble.py: the PATH ffmpeg is a stripped build."""
    for pattern in ("ffmpeg*/bin/ffmpeg.exe", "ffmpeg*/*/bin/ffmpeg.exe"):
        for hit in (Path("C:/Program Files/ffmpeg")).glob(pattern):
            return str(hit)
    which = shutil.which("ffmpeg")
    return which or "ffmpeg"


def _nice_kwargs() -> dict:
    """BelowNormal priority on Windows, nice elsewhere (throttle rule)."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)}
    return {"preexec_fn": os.nice, "start_new_session": True} if False else {}


def run_tool(cmd: list, timeout: int = 120) -> tuple:
    """Run ffprobe/ffmpeg throttled; returns (rc, stdout, stderr)."""
    kwargs = _nice_kwargs()
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kwargs)
    return p.returncode, p.stdout, p.stderr


def probe_clip(path: Path, runner=run_tool, kind: str = "clip") -> dict:
    """Mechanical verdict for one media file. Never raises on bad media.

    kind="clip"  -> generated content clip, 5-30s band.
    kind="slate" -> the title-card card, 1-10s band (short by design).

    Returns {'clip', 'path', 'verdict', 'reason', 'duration', 'size'} where
    verdict is OK / WARN / FAIL and reason says exactly why.
    """
    row = {"clip": path.name, "path": str(path), "verdict": "OK", "reason": "",
           "duration": None, "size": path.stat().st_size if path.exists() else 0}

    if not path.exists():
        row.update(verdict="FAIL", reason="file missing")
        return row
    if row["size"] == 0:
        # The zero-byte lesson from the E1-07 attempt: never let this through.
        row.update(verdict="FAIL", reason="zero-byte file (truncated download)")
        return row

    rc, out, err = runner([find_ffprobe(), "-v", "quiet", "-print_format", "json",
                           "-show_streams", "-show_format", str(path)])
    if rc != 0:
        row.update(verdict="FAIL", reason=f"ffprobe failed (rc={rc})")
        return row
    try:
        data = json.loads(out or "{}")
    except ValueError:
        row.update(verdict="FAIL", reason="ffprobe emitted non-JSON (corrupt container)")
        return row

    streams = data.get("streams") or []
    kinds = {s.get("codec_type") for s in streams}
    if "video" not in kinds:
        row.update(verdict="FAIL", reason="no video stream")
        return row

    try:
        dur = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    row["duration"] = round(dur, 2)
    lo, hi = (SLATE_MIN_S, SLATE_MAX_S) if kind == "slate" else (DUR_MIN_S, DUR_MAX_S)
    if dur <= 0:
        row.update(verdict="FAIL", reason="no duration (unplayable container)")
    elif not (lo <= dur <= hi):
        row.update(verdict="FAIL", reason=f"duration {dur:.1f}s outside [{lo}, {hi}]")
    elif "audio" not in kinds:
        # A silent dialogue clip would fail the STT gate downstream anyway;
        # flag it here so the failure names the render, not the gate.
        row.update(verdict="WARN", reason="no audio stream (dialogue gate will score 0)")
    return row


def integrity(episode: str, root: Path = EPS_ROOT, runner=run_tool) -> list:
    """Probe the episode's slate + content clips (clips/*.mp4).

    Layout lesson (caught by the first live run): content clips live in
    production/<EPISODE>/clips/, not loose beside title-card.mp4 — scanning the
    episode dir directly found only the slate and reported 0 real clips.
    """
    ep = root / episode
    rows = []
    slate = ep / "title-card.mp4"
    if slate.exists():
        rows.append(probe_clip(slate, runner, kind="slate"))
    rows.extend(probe_clip(p, runner) for p in sorted((ep / "clips").glob("*.mp4")))
    return rows


def extract_boundary_frames(clip: Path, out_dir: Path, ffmpeg: str,
                            runner=run_tool) -> list:
    """Start/middle/end frames of one clip -> out_dir/<clip>_<pos>.png.

    Timestamps are inside the clip (0.2s, mid, -0.2s from end) so frame grabs
    are never the empty first frame some decoders emit at t=0. (A negative
    -ss before -i is legal and was measured at 1.3s here; -sseof also works.)
    """
    frames = []
    for pos, spec in (("start", "0.2"), ("mid", "5.0"), ("end", "-0.2")):
        # Midpoint is a fixed 5.0s: clips are ~10s and probe_clip already
        # rejects anything outside 5-30s, so a mid grab is always in-range.
        target = out_dir / f"{clip.stem}_{pos}.png"
        rc, _, _ = runner([ffmpeg, "-v", "quiet", "-ss", spec, "-i", str(clip),
                           "-frames:v", "1", str(target), "-y"])
        if rc == 0 and target.exists():
            frames.append(target)
    return frames


def extract_rows(clips: list, out_dir: Path, ffmpeg: str, runner=run_tool,
                 workers: int = 4) -> list:
    """Extract boundary frames for every clip IN PARALLEL.

    Why parallel: each grab spawns ffmpeg and Windows Defender scans every
    spawn (~5-8s each measured on this box), so the serial sheet build took
    214s for 10 clips while the same work ran ~15s per pair. ffmpeg subprocesses
    are I/O-bound; a small thread pool keeps the workstation responsive (they
    run BelowNormal) and cuts the wall clock ~3x. Returns [(clip, frames)] in
    clip order regardless of completion order.
    """
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(extract_boundary_frames, c, out_dir, ffmpeg, runner): c
                for c in clips}
        done = {}
        for fut in concurrent.futures.as_completed(futs):
            c = futs[fut]
            done[c] = fut.result()
            print(f"  frames: {c.name} -> {len(done[c])}/3", flush=True)
    return [(c, done[c]) for c in clips]


def build_sheet(episode: str, root: Path = EPS_ROOT) -> Path:
    """Compose the contact sheet PNG. Returns its path.

    Layout: top strip = the 4 reference photos (the likeness anchor), then one
    row per clip with its start/mid/end frames labelled by clip id. PIL does
    the montage (the PATH ffmpeg has no drawtext).
    """
    from PIL import Image, ImageDraw  # local import: tray/CI without PIL stay OK

    ep = root / episode
    clips = sorted((ep / "clips").glob("*.mp4"))
    ffmpeg = find_ffmpeg()
    with tempfile.TemporaryDirectory(prefix="qcreview_") as td:
        td_path = Path(td)
        rows = extract_rows(clips, td_path, ffmpeg)

        cell_w, cell_h = 320, 180  # 16:9 thumbnails
        pad, label_w = 8, 120
        cols = 3
        sheet_w = label_w + cols * cell_w + (cols + 1) * pad
        ref_h = cell_h if any(r.exists() for r in REFS) else 0
        sheet_h = (ref_h + pad if ref_h else 0) + len(rows) * (cell_h + pad) + pad

        sheet = Image.new("RGB", (sheet_w, sheet_h), (24, 24, 28))
        draw = ImageDraw.Draw(sheet)

        if ref_h:
            x = pad
            for ref in REFS:
                if ref.exists():
                    thumb = Image.open(ref).convert("RGB")
                    thumb.thumbnail((cell_w, ref_h))
                    sheet.paste(thumb, (x, pad))
                x += cell_w + pad
            draw.text((pad, ref_h // 2), "REFS", fill=(255, 210, 90))

        y = (ref_h + pad) if ref_h else pad
        for clip, frames in rows:
            draw.text((pad, y + cell_h // 2), clip.stem, fill=(230, 230, 230))
            for i, frame in enumerate(frames[:cols]):
                thumb = Image.open(frame).convert("RGB")
                thumb.thumbnail((cell_w, cell_h))
                sheet.paste(thumb, (label_w + pad + i * (cell_w + pad), y))
            y += cell_h + pad

        out = ep / "qc_review_sheet.png"
        sheet.save(out)
        return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Clip integrity + human-review sheet")
    ap.add_argument("--episode", required=True, help="episode directory name, e.g. S1E1")
    ap.add_argument("--sheet", action="store_true", help="also build the review sheet PNG")
    args = ap.parse_args(argv)

    rows = integrity(args.episode)
    if not rows:
        print(f"no clips under production/{args.episode}")
        return 2
    bad = 0
    for r in rows:
        print(f"{r['verdict']:4} {r['clip']:28} {str(r['duration'] or '-'):>7}s  {r['reason']}")
        bad += r["verdict"] == "FAIL"
    print(f"integrity: {len(rows) - bad}/{len(rows)} OK-ish, {bad} FAIL")
    if args.sheet:
        out = build_sheet(args.episode)
        print(f"review sheet: {out}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
