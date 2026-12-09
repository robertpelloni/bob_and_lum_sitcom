#!/usr/bin/env python3
"""Shotlist-driven episode assembly + boundary QC for Bob & Lum production.

Why this exists: assembly used to be a hand-run ffmpeg concat with manual
duration math and eyeballed seam frames (IDEAS.md 2026-12-07 item: "Automated
assembly + boundary QC"). This tool reads shotlist.csv as the single source of
truth for clip order and expected durations, refuses to silently paper over
missing clips, and machine-verifies the result: per-clip specs, seam timeline,
full-decode integrity, and a frame at every boundary for eyeballing.

It also encodes the two hard-won ffmpeg lessons from the first assembly:
  * The PATH ffmpeg is a STRIPPED build (no libx264, no drawtext) — the tool
    discovers and prefers the essentials build under C:\\Program Files\\ffmpeg.
  * A concat-demuxer `-r` conversion against mixed-fps inputs duplicated
    thousands of frames (733s output for 104s of content). Instead every input
    is normalized per-stream through the concat FILTER (fps=24, aresample).

Usage:
  python production/assemble.py --episode S1E1            # assemble + QC
  python production/assemble.py --episode S1E1 --check    # QC only, no encode
  python production/assemble.py --episode S1E1 --allow-partial
"""
import argparse
import csv
import io
import json
import pathlib
import shutil
import subprocess

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

# Clip specs the generator guarantees (all Nov 22 + Dec 7 Gemini output).
TARGET_W, TARGET_H, TARGET_FPS = 1280, 720, 24
TARGET_AR, TARGET_CH = 48000, 2
DURATION_TOLERANCE_S = 0.25      # generator emits 10.027s against a 10s spec
SEAM_TOLERANCE_S = 0.15          # accumulated float drift across 18 segments


def find_ffmpeg():
    """Prefer the essentials build: the PATH ffmpeg lacks libx264/drawtext."""
    # Layout on this machine: C:\Program Files\ffmpeg\ffmpeg-<ver>-essentials_build\bin\ffmpeg.exe
    candidates = []
    for pattern in ("ffmpeg*/bin/ffmpeg.exe", "ffmpeg*/*/bin/ffmpeg.exe"):
        candidates += sorted(pathlib.Path(r"C:\Program Files").glob(pattern), reverse=True)
    which = shutil.which("ffmpeg")
    for exe in [*candidates, which]:
        if not exe:
            continue
        try:
            out = subprocess.run([str(exe), "-hide_banner", "-encoders"],
                                 capture_output=True, text=True, timeout=30).stdout
            if "libx264" in out:
                return pathlib.Path(exe)
        except Exception as e:  # locked/missing binary; try the next candidate
            print(f"  (skipping {exe}: {e.__class__.__name__})")
    raise SystemExit("no ffmpeg with libx264 found (PATH build is stripped)")


def ffprobe(exe, path):
    """Return (duration_s, width, height, has_audio) for a media file."""
    probe = exe.parent / "ffprobe.exe"
    if not probe.exists():
        probe = pathlib.Path(shutil.which("ffprobe") or "")
    r = subprocess.run([str(probe), "-v", "error", "-show_entries",
                        "format=duration:stream=codec_type,width,height",
                        "-of", "json", str(path)], capture_output=True, text=True, timeout=60)
    try:
        d = json.loads(r.stdout or "{}")
        dur = float(d.get("format", {}).get("duration", 0))
    except (json.JSONDecodeError, TypeError, ValueError):
        # ffprobe garbage output or an "N/A" duration (corrupt file): degrade to
        # empty specs so the caller's checks FLAG the clip instead of crashing.
        d, dur = {}, 0.0
    streams = d.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    return dur, v.get("width", 0), v.get("height", 0), has_audio


def load_plan(episode, clips_dir="clips", ep_dir=None):
    """Read shotlist.csv into the ordered assembly plan (source of truth)."""
    ep_dir = pathlib.Path(ep_dir) if ep_dir else REPO_ROOT / "production" / episode
    shotlist = ep_dir / "shotlist.csv"
    if not shotlist.exists():
        raise SystemExit(f"no shotlist at {shotlist} (episode {episode} not prepared)")
    rows = list(csv.reader(io.StringIO(shotlist.read_text(encoding="utf-8"))))
    hdr = rows[0]
    plan = []
    for r in rows[1:]:
        if not r:
            continue
        d = dict(zip(hdr, r, strict=False))  # rows may drop trailing empty columns
        clip_id = d["clip_id"]
        if clip_id.endswith("-00") or d["kind"] == "title card":
            src = ep_dir / "title-card.mp4"
        else:
            src = ep_dir / clips_dir / f"{clip_id}.mp4"
        try:
            expected_s = float(d["duration_s"] or 10)
        except (TypeError, ValueError):
            # Garbage in the shotlist's duration_s: keep assembling but SAY SO —
            # a silent default would hide a malformed source-of-truth row.
            print(f"WARN: {clip_id} duration_s={d['duration_s']!r} not numeric; assuming 10s")
            expected_s = 10.0
        plan.append({"id": clip_id, "src": src, "expected_s": expected_s})
    return ep_dir, plan


def check_inputs(plan):
    """Per-clip spec check. Returns (present, problems)."""
    problems = []
    present = []
    for item in plan:
        if not item["src"].exists():
            problems.append(f"{item['id']}: MISSING {item['src'].name}")
            continue
        dur, w, h, audio = ffprobe(FFMPEG, item["src"])
        item["actual_s"] = dur
        if abs(dur - item["expected_s"]) > DURATION_TOLERANCE_S:
            problems.append(f"{item['id']}: duration {dur:.2f}s != expected {item['expected_s']}s")
        if (w, h) != (TARGET_W, TARGET_H):
            problems.append(f"{item['id']}: {w}x{h} != {TARGET_W}x{TARGET_H}")
        if not audio:
            problems.append(f"{item['id']}: NO AUDIO STREAM")
        present.append(item)
    return present, problems


def build(episode, plan_present, out_path):
    """Concat with per-input stream normalization (see module docstring)."""
    ep_dir = REPO_ROOT / "production" / episode
    n = len(plan_present)
    parts = []
    for i, item in enumerate(plan_present):
        parts.append(f"[{i}:v]fps={TARGET_FPS},scale={TARGET_W}:{TARGET_H},setsar=1[v{i}]")
        parts.append(f"[{i}:a]aresample={TARGET_AR},aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]")
    parts.append("".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[outv][outa]")
    cmd = [str(FFMPEG), "-v", "warning"]
    for item in plan_present:
        cmd += ["-i", str(item["src"])]
    cmd += ["-filter_complex", ";".join(parts), "-map", "[outv]", "-map", "[outa]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", str(out_path), "-y"]
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ep_dir))
    if r.returncode != 0:
        raise SystemExit(f"encode failed:\n{r.stderr[-800:]}")
    return out_path


def check_output(out_path, plan_present, frames_dir=None):
    """Assembly QC: duration math, full decode, one frame per seam."""
    problems = []
    # Sum MEASURED input durations: the nominal CSV spec (10s) and the actual
    # generator output (10.027s) differ on purpose; the concat can only equal
    # the measured sum.
    expected_total = sum(i.get("actual_s", i["expected_s"]) for i in plan_present)
    dur, w, h, audio = ffprobe(FFMPEG, out_path)
    if abs(dur - expected_total) > SEAM_TOLERANCE_S:
        problems.append(f"TOTAL duration {dur:.3f}s != sum of measured parts {expected_total:.3f}s")
    if (w, h) != (TARGET_W, TARGET_H):
        problems.append(f"output {w}x{h} != {TARGET_W}x{TARGET_H}")
    # Full-decode integrity: any corrupt seam surfaces as a decode error here.
    r = subprocess.run([str(FFMPEG), "-v", "error", "-i", str(out_path), "-f", "null", "-"],
                       capture_output=True, text=True)
    if r.returncode != 0 or r.stderr.strip():
        problems.append(f"decode errors: {r.stderr.strip()[:300]}")
    # Boundary frames: one frame just after each seam, for eyeballing.
    if frames_dir:
        frames_dir.mkdir(parents=True, exist_ok=True)
        t = 0.0
        for i, item in enumerate(plan_present[:-1], 1):
            t += item["expected_s"]
            subprocess.run([str(FFMPEG), "-v", "error", "-ss", f"{t + 0.1:.3f}",
                            "-i", str(out_path), "-frames:v", "1", "-q:v", "3",
                            str(frames_dir / f"seam_{i:02d}.jpg"), "-y"], timeout=120)
    return dur, problems


FFMPEG = None


def main():
    global FFMPEG
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode", default="S1E1")
    ap.add_argument("--check", action="store_true", help="QC only, no encode")
    ap.add_argument("--clips-dir", default="clips",
                    help="clip source dir under the episode dir (default: clips; "
                         "clips_tts for the TTS voice treatment — v1.8.28)")
    ap.add_argument("--allow-partial", action="store_true",
                    help="assemble whatever clips exist (missing ones are reported, not fatal)")
    a = ap.parse_args()
    FFMPEG = find_ffmpeg()
    print(f"ffmpeg: {FFMPEG}")

    ep_dir, plan = load_plan(a.episode, clips_dir=a.clips_dir)
    present, problems = check_inputs(plan)
    missing = [i["id"] for i in plan if i not in present]
    print(f"plan: {len(plan)} segments, {len(present)} present, missing: {missing or 'none'}")
    for p in problems:
        print("  INPUT-ISSUE:", p)
    if missing and not a.allow_partial:
        raise SystemExit("refusing to assemble with missing clips (use --allow-partial)")
    if not present:
        raise SystemExit("nothing to assemble")

    if a.check:
        print("check-only mode: skipping encode")
        return

    first, last = present[0]["id"], present[-1]["id"]
    # The audio treatment is part of the OUTPUT NAME: without it, a tts run
    # and a generated run would clobber each other (caught in the v1.8.30
    # rehearsal planning — the old partial had to be backed up by hand).
    treatment = "" if a.clips_dir == "clips" else f"-{a.clips_dir}"
    out = ep_dir / "assembled" / f"{a.episode}_{'partial' if missing else 'full'}_{first}-{last}{treatment}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    build(a.episode, present, out)
    dur, oprobs = check_output(out, present, frames_dir=ep_dir / "assembled" / "seams")
    print(f"assembled: {out.relative_to(REPO_ROOT)} ({out.stat().st_size} bytes, {dur:.3f}s)")
    for p in oprobs:
        print("  OUTPUT-ISSUE:", p)
    # Verdict covers only what was ASSEMBLED: known-missing clips (the reason
    # this is a partial) are reported above but do not fail the segments present.
    input_issues = [x for x in problems if "MISSING" not in x]
    verdict = "PASS (partial)" if not (input_issues or oprobs) and missing else               "PASS" if not (input_issues or oprobs) else "FAIL — see issues above"
    print("QC:", verdict)
    print(f"seam frames: {(ep_dir / 'assembled' / 'seams')} (one per boundary, for eyeballing)")


if __name__ == "__main__":
    main()
