#!/usr/bin/env python3
"""Animatic (animatic.py) — storyboard pacing pass BEFORE generation quota.

Why this exists (IDEAS.md #5): the 22 missing clips are gated on a provider
decision, but pacing is a creative question that does not need pixels. This
tool builds a watchable animatic from what already exists — shotlist order,
reference stills (or mid-frames of any rendered clip), and the staged TTS
dialogue tracks — so Robert can review timing in minutes instead of after a
full generation batch.

What a segment is:
  * STILL  — mid-frame of the rendered clip when one exists; else a labelled
             slate on a reference photo (drawtext works on the essentials
             ffmpeg; the PATH build is stripped and is never selected).
  * AUDIO  — the staged `audio/<clip>.wav` when present; else a scratch TTS
             render from the shotlist (same voice map / same seam as
             tts_pass); else silence at the shotlist duration.
  * MOTION — a slow Ken Burns zoom on the still (zoompan), duration =
             max(shotlist duration, audio duration + tail pad).

Honest scope: this is a TIMING / PACING tool. It does not judge likeness,
does not invent dialogue, and does not replace generated clips. Missing-clip
segments are explicitly labelled `pending` in the report and on the slate.

Usage:
    python production/animatic.py --episode S1E1
    python production/animatic.py --episode S1E1 --no-render   # skip scratch TTS
    python production/animatic.py --episode S1E1 --check       # plan only
"""
from __future__ import annotations

import argparse
import csv
import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EPS_ROOT = REPO_ROOT / "production"

# Output contract matches assemble.py (the animatic is preview-shaped, but the
# same 1280x720@24 keeps it playable everywhere the episodes are).
TARGET_W, TARGET_H, TARGET_FPS = 1280, 720, 24
TAIL_PAD_S = 0.4            # breathe after the last spoken line
MIN_SEG_S, MAX_SEG_S = 1.5, 20.0
REF_NAMES = (
    "actual-duo.jpg",
    "actual-bob-portrait.jpg",
    "actual-lum-front.jpg",
    "actual-bob-grin.jpg",
    "actual-lum-profile.jpg",
)


def find_ffmpeg() -> Path:
    """Same essentials-build preference as assemble.py (PATH ffmpeg is stripped)."""
    import assemble
    return assemble.find_ffmpeg()


def ffprobe(exe: Path, path: Path):
    """(duration_s, width, height, has_audio) — reuses assemble's probe."""
    import assemble
    return assemble.ffprobe(exe, path)


def load_shotlist(episode: str, root: Path = EPS_ROOT) -> list:
    """Every shotlist row in order, including the title card.

    Unlike tts_pass.clip_rows (dialogue only), the animatic covers the full
    episode so pacing includes visual beats and the slate.
    """
    sl = root / episode / "shotlist.csv"
    rows = []
    try:
        with open(sl, encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                try:
                    dur = float(row.get("duration_s") or 10)
                except (TypeError, ValueError):
                    dur = 10.0
                rows.append({
                    "clip_id": row["clip_id"],
                    "kind": (row.get("kind") or "").strip(),
                    "dialogue": row.get("dialogue") or "",
                    "duration_s": dur,
                })
    except OSError as exc:
        raise ValueError(f"shotlist unreadable: {sl}: {exc}") from exc
    if not rows:
        raise ValueError(f"shotlist has no rows: {sl}")
    return rows


def is_title(row: dict) -> bool:
    return row["clip_id"].endswith("-00") or row["kind"] == "title card"


def pick_still(row: dict, ep_dir: Path, refs_dir: Path, index: int) -> dict:
    """Choose the still for one segment. Priority: clip mid-frame > title card
    frame > cycled reference photo > solid colour slate.

    Returns {"path": Path|None, "source": label, "pending": bool}.
    """
    clip_id = row["clip_id"]
    if is_title(row):
        title = ep_dir / "title-card.mp4"
        if title.exists():
            return {"path": title, "source": "title-card-frame", "pending": False,
                    "needs_frame_extract": True}
    else:
        clip = ep_dir / "clips" / f"{clip_id}.mp4"
        if clip.exists():
            return {"path": clip, "source": "clip-frame", "pending": False,
                    "needs_frame_extract": True}

    refs = [refs_dir / n for n in REF_NAMES if (refs_dir / n).exists()]
    if refs:
        ref = refs[index % len(refs)]
        return {"path": ref, "source": f"ref:{ref.name}", "pending": True,
                "needs_frame_extract": False}
    return {"path": None, "source": "slate", "pending": True,
            "needs_frame_extract": False}


def segment_duration(audio_s: float | None, shotlist_s: float) -> float:
    """Segment length: fit the speech, honour the shotlist, stay in band."""
    base = shotlist_s if shotlist_s > 0 else 10.0
    if audio_s is not None and audio_s > 0:
        base = max(base, audio_s + TAIL_PAD_S)
    return max(MIN_SEG_S, min(MAX_SEG_S, base))


def extract_still_cmd(ffmpeg: Path, src: Path, out: Path, at_s: float) -> list:
    """Pull a single mid-frame JPEG from a clip/title card."""
    return [str(ffmpeg), "-v", "error", "-ss", f"{at_s:.3f}", "-i", str(src),
            "-frames:v", "1", "-q:v", "3", str(out), "-y"]


def slate_still_cmd(ffmpeg: Path, out: Path, clip_id: str, label: str) -> list:
    """Solid-colour labelled slate (fallback when no ref photo exists)."""
    text = f"{clip_id}  {label}".replace(":", r"\:")
    return [str(ffmpeg), "-v", "error",
            "-f", "lavfi", "-i", f"color=c=0x1a1a2e:s={TARGET_W}x{TARGET_H}:d=1",
            "-vf", f"drawtext=text='{text}':fontcolor=white:fontsize=48:"
                   f"x=(w-text_w)/2:y=(h-text_h)/2",
            "-frames:v", "1", str(out), "-y"]


def label_still_cmd(ffmpeg: Path, src: Path, out: Path, clip_id: str,
                    status: str) -> list:
    """Burn clip_id + status onto a reference still (pending vs ready)."""
    text = f"{clip_id}  {status}".replace(":", r"\:")
    return [str(ffmpeg), "-v", "error", "-i", str(src),
            "-vf", f"scale={TARGET_W}:{TARGET_H}:force_original_aspect_ratio=increase,"
                   f"crop={TARGET_W}:{TARGET_H},"
                   f"drawtext=text='{text}':fontcolor=white:fontsize=42:"
                   f"box=1:boxcolor=black@0.55:boxborderw=12:x=24:y=24",
            "-frames:v", "1", str(out), "-y"]


def kenburns_cmd(ffmpeg: Path, still: Path, audio: Path | None, out: Path,
                 duration: float) -> list:
    """One animatic segment: Ken Burns still + audio, 1280x720@24.

    EVERY segment gets a stereo AAC track (real TTS or anullsrc silence).
    Mixed audio/video-only inputs made the concat filter reject the graph —
    the same stream-shape lesson assemble.py already encoded.
    """
    frames = max(1, int(round(duration * TARGET_FPS)))
    # Slow push-in. zoompan's d is the OUTPUT frame count of the filter, so it
    # must match the held duration or the segment ends early / duplicates.
    zoom = (
        f"scale={TARGET_W * 2}:{TARGET_H * 2}:force_original_aspect_ratio=increase,"
        f"crop={TARGET_W * 2}:{TARGET_H * 2},"
        f"zoompan=z='min(zoom+0.0009,1.20)'"
        f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
        f":d={frames}:s={TARGET_W}x{TARGET_H}:fps={TARGET_FPS}"
    )
    cmd = [str(ffmpeg), "-v", "error", "-loop", "1", "-t", f"{duration:.3f}",
           "-i", str(still)]
    if audio is not None:
        cmd += ["-i", str(audio), "-filter_complex",
                f"[0:v]{zoom}[v];[1:a]aresample=48000,"
                f"aformat=sample_fmts=fltp:channel_layouts=stereo[a]"]
    else:
        cmd += ["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={duration:.3f}",
                "-filter_complex",
                f"[0:v]{zoom}[v];[1:a]aresample=48000,"
                f"aformat=sample_fmts=fltp:channel_layouts=stereo[a]"]
    cmd += ["-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "20",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
            "-t", f"{duration:.3f}", str(out), "-y"]
    return cmd


def concat_cmd(ffmpeg: Path, parts: list, out: Path) -> list:
    """Concat normalized segments (same fps/size/audio contract as assemble)."""
    n = len(parts)
    inputs, labels = [], []
    for i, part in enumerate(parts):
        inputs += ["-i", str(part)]
        # Animatic segments are already 1280x720@24 stereo; still re-normalize
        # so a single odd segment cannot poison the concat (assemble lesson).
        labels.append(
            f"[{i}:v]fps={TARGET_FPS},scale={TARGET_W}:{TARGET_H},"
            f"setsar=1[v{i}];"
            f"[{i}:a]aresample=48000,"
            f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]"
        )
    filt = ";".join(labels) + ";" + \
        "".join(f"[v{i}][a{i}]" for i in range(n)) + \
        f"concat=n={n}:v=1:a=1[outv][outa]"
    return [str(ffmpeg), "-v", "error", *inputs,
            "-filter_complex", filt, "-map", "[outv]", "-map", "[outa]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "20",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
            str(out), "-y"]


def plan_segments(rows: list, ep_dir: Path, refs_dir: Path, audio_dir: Path) -> list:
    """Pure inventory of every animatic segment (no ffmpeg, no TTS)."""
    plan = []
    for i, row in enumerate(rows):
        still = pick_still(row, ep_dir, refs_dir, i)
        track = audio_dir / f"{row['clip_id']}.wav"
        has_track = track.exists()
        audio_s = None
        if has_track:
            # Duration comes from the file only at build time; the plan marks
            # presence so --check stays offline.
            audio_s = None
        plan.append({
            "clip_id": row["clip_id"],
            "kind": row["kind"],
            "still_source": still["source"],
            "still_path": still["path"],
            "needs_frame_extract": still["needs_frame_extract"],
            "pending": still["pending"] and not is_title(row),
            "audio": str(track) if has_track else None,
            "shotlist_s": row["duration_s"],
            "dialogue": row["dialogue"],
            "audio_s": audio_s,
        })
    return plan


def ensure_still(ffmpeg: Path, item: dict, work: Path) -> Path:
    """Materialize the still JPEG for one segment (extract or label)."""
    work.mkdir(parents=True, exist_ok=True)
    out = work / f"{item['clip_id']}_still.jpg"
    src = item["still_path"]
    if item["needs_frame_extract"] and src is not None and src.exists():
        dur, _, _, _ = ffprobe(ffmpeg, src)
        at = (dur / 2.0) if dur and dur > 0 else 0.5
        subprocess.run(extract_still_cmd(ffmpeg, src, out, at), check=True)
        return out
    if src is not None and src.exists():
        status = "PENDING generation" if item["pending"] else "ready"
        subprocess.run(label_still_cmd(ffmpeg, src, out, item["clip_id"], status),
                       check=True)
        return out
    status = "PENDING generation" if item["pending"] else "ready"
    subprocess.run(slate_still_cmd(ffmpeg, out, item["clip_id"], status), check=True)
    return out


def ensure_audio(ffmpeg: Path, item: dict, ep_dir: Path, work: Path,
                 render_scratch: bool, vmap: dict | None, synth=None) -> tuple:
    """Return (audio_path_or_None, duration_s_or_None, source_label)."""
    if item["audio"] and Path(item["audio"]).exists():
        return Path(item["audio"]), None, "staged-tts"

    if not render_scratch or not (item["dialogue"] or "").strip():
        return None, None, "silence" if not (item["dialogue"] or "").strip() \
            else "silence(no-render)"

    # Scratch TTS lives beside the animatic work dir — never overwrites the
    # staged production/<EP>/audio/ tracks (those are gated artifacts).
    import tts_pass
    if vmap is None:
        vmap = tts_pass.load_voice_map()
    if synth is None:
        synth = tts_pass.default_synth
    lines = tts_pass.split_dialogue(item["dialogue"])
    if not lines:
        return None, None, "silence(no-lines)"
    row = {"clip_id": item["clip_id"], "lines": lines, "duration_s": item["shotlist_s"]}
    scratch_dir = work / "scratch_audio"
    result = tts_pass.render_track(row, vmap, scratch_dir, synth)
    if result.get("track") and Path(result["track"]).exists():
        return Path(result["track"]), None, "scratch-tts"
    return None, None, "silence(render-failed)"


def build_animatic(episode: str, root: Path = EPS_ROOT, render_scratch: bool = True,
                   check_only: bool = False, synth=None) -> dict:
    """Build (or plan) the animatic. Returns a report dict."""
    ep_dir = root / episode
    refs_dir = root / "refs"
    audio_dir = ep_dir / "audio"
    out_dir = ep_dir / "assembled"
    work = ep_dir / "animatic_work"

    rows = load_shotlist(episode, root)
    plan = plan_segments(rows, ep_dir, refs_dir, audio_dir)

    if check_only:
        return {"episode": episode, "mode": "check", "segments": plan,
                "output": None, "rows": _summarize(plan, planned=True)}

    ffmpeg = find_ffmpeg()
    out_dir.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)

    vmap = None
    if render_scratch:
        import tts_pass
        try:
            vmap = tts_pass.load_voice_map()
        except ValueError as exc:
            print(f"WARN: voice map unavailable ({exc}); scratch TTS disabled")
            render_scratch = False

    segment_files = []
    for item in plan:
        still = ensure_still(ffmpeg, item, work)
        audio, audio_s, audio_src = ensure_audio(
            ffmpeg, item, ep_dir, work, render_scratch, vmap, synth)
        if audio is not None and audio_s is None:
            audio_s, _, _, _ = ffprobe(ffmpeg, audio)
        item["audio_source"] = audio_src
        item["audio_s"] = audio_s
        item["duration_s"] = segment_duration(audio_s, item["shotlist_s"])

        seg = work / f"{item['clip_id']}.mp4"
        cmd = kenburns_cmd(ffmpeg, still, audio, seg, item["duration_s"])
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0 or not seg.exists():
            item["build"] = f"FAIL: {r.stderr.strip()[-200:]}"
            continue
        item["build"] = "ok"
        segment_files.append(seg)

    if not segment_files:
        return {"episode": episode, "mode": "build", "output": None,
                "rows": _summarize(plan, planned=False),
                "error": "no segments built"}

    out_path = out_dir / f"{episode}_animatic.mp4"
    r = subprocess.run(concat_cmd(ffmpeg, segment_files, out_path),
                       capture_output=True, text=True)
    if r.returncode != 0 or not out_path.exists():
        return {"episode": episode, "mode": "build", "output": None,
                "rows": _summarize(plan, planned=False),
                "error": f"concat failed: {r.stderr.strip()[-200:]}"}

    dur, w, h, _ = ffprobe(ffmpeg, out_path)
    return {
        "episode": episode,
        "mode": "build",
        "output": str(out_path),
        "output_s": dur,
        "output_wh": [w, h],
        "segments_built": len(segment_files),
        "segments_planned": len(plan),
        "rows": _summarize(plan, planned=False),
        "plan": plan,
    }


def _summarize(plan: list, planned: bool) -> list:
    rows = []
    for item in plan:
        rows.append({
            "clip_id": item["clip_id"],
            "pending": item.get("pending", False),
            "still": item.get("still_source"),
            "audio": item.get("audio_source") or ("staged-tts" if item.get("audio") else "silence"),
            "duration_s": item.get("duration_s"),
            "shotlist_s": item["shotlist_s"],
            "build": item.get("build", "planned" if planned else "?"),
        })
    return rows


def format_report(report: dict) -> str:
    lines = [f"# Animatic — {report['episode']} ({report['mode']})",
             ""]
    if report.get("error"):
        lines.append(f"ERROR: {report['error']}")
        lines.append("")
    if report.get("output"):
        lines.append(f"output: {report['output']}")
        lines.append(f"  duration: {report.get('output_s', 0):.2f}s  "
                     f"{report.get('output_wh')}")
        lines.append(f"  segments: {report.get('segments_built')}/"
                     f"{report.get('segments_planned')}")
        lines.append("")
    lines.append("| clip | pending | still | audio | dur | shotlist | build |")
    lines.append("|------|---------|-------|-------|-----|----------|-------|")
    for row in report.get("rows", []):
        dur = row.get("duration_s")
        dur_s = f"{dur:.2f}" if isinstance(dur, (int, float)) else "-"
        lines.append(
            f"| {row['clip_id']} | {'YES' if row['pending'] else 'no'} "
            f"| {row['still']} | {row['audio']} | {dur_s} "
            f"| {row['shotlist_s']:.2f} | {row['build']} |"
        )
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--episode", default="S1E1")
    ap.add_argument("--check", action="store_true",
                    help="plan only — no ffmpeg, no TTS")
    ap.add_argument("--no-render", action="store_true",
                    help="never synthesize scratch TTS (staged tracks only)")
    a = ap.parse_args(argv)

    report = build_animatic(a.episode, render_scratch=not a.no_render,
                            check_only=a.check)
    print(format_report(report))
    if report.get("error"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
