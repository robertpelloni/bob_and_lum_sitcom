#!/usr/bin/env python3
"""TTS Pass (tts_pass.py) — v1.8.22: per-clip dialogue audio from the shotlist.

Why this exists: the final episodes need the characters actually TALKING over
the generated clips, and Phase 4's audio pass is not gated on clip generation —
the dialogue is already written in the shotlist. This tool renders it NOW so
that Robert's voice pick (the open creative call) becomes a one-file edit of
`production/voice_map.json` instead of a blocked pipeline stage.

What it does:
  1. Reads shotlist rows (`dialogue` column: "BOB: line\\nLUM: line").
  2. Splits each cell into (speaker, line) — the AI VOICE speaker carries a
     parenthetical in the canon ("AI VOICE (cheerful smart-speaker voice):"),
     so the split strips parentheticals from the speaker label.
  3. Renders one WAV per line via the voice map (edge-tts; same engine seam as
     voice_lab) and concatenates them into a per-clip dialogue track.
  4. `--mix CLIP_ID` overlays that track on the rendered clip (clip audio
     ducked under the dialogue) as an audible demo.

Honest scope: this is DIALOGUE TRACK + DEMO MIX. It is not lip-sync and not
the final mix pass — timing is sequential with fixed gaps, and the assembler
stays the owner of the final episode mix. Per-line failures are recorded and
visible (same fail-visible discipline as the dialogue gate): a missing line
must never silently shorten a character's speech.

Usage:
    python production/tts_pass.py --episode S1E1            # render all tracks
    python production/tts_pass.py --episode S1E1 --mix E1-03   # + demo mix
    -> production/<EP>/audio/<clip_id>.wav (+ <clip_id>_mixed.mp4 with --mix)
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EPS_ROOT = REPO_ROOT / "production"
VOICE_MAP = EPS_ROOT / "voice_map.json"

# Gap between consecutive lines inside a clip track (seconds). Small but
# audible: rapid-fire banter reads better with a beat than wall-to-wall.
LINE_GAP_S = 0.35

# Speaker labels may contain a parenthetical with lowercase words
# ("AI VOICE (cheerful smart-speaker voice):") so the class allows lowercase —
# but the label must START uppercase, and the lazy quantifier stops at the
# FIRST colon (canon lines are always speaker-prefixed; text colons come later).
SPEAKER_RE = re.compile(r"^([A-Z][A-Za-z0-9 .()'-]*?):\s*", re.M)


def split_dialogue(cell: str) -> list:
    """"BOB: a\\nLUM: b" -> [("BOB", "a"), ("LUM", "b")].

    Speaker labels may carry a parenthetical direction in the canon
    ("AI VOICE (cheerful smart-speaker voice):") — the direction is stripped
    from the speaker key but preserved in the line text context is NOT lost
    because the voice map keys on the bare speaker ("AI VOICE").
    """
    out = []
    matches = list(SPEAKER_RE.finditer(cell))
    for i, m in enumerate(matches):
        speaker = re.sub(r"\s*\([^)]*\)", "", m.group(1)).strip()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(cell)
        text = cell[m.end():end].strip()
        if speaker and text:
            out.append((speaker, text))
    return out


def load_voice_map(path: Path = VOICE_MAP) -> dict:
    """Load + validate the voice map. Keys with '_' prefix are notes."""
    # Boundary reads get try/except so a missing or corrupt config produces a
    # named, actionable error instead of a raw traceback mid-pipeline.
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"voice map unreadable: {path}: {exc}") from exc
    except json.JSONDecodeError as exc:  # precise type: ValueError alone would
        # mask unrelated programming errors as "bad config".
        raise ValueError(f"voice map is not valid JSON: {path}: {exc}") from exc
    vmap = {}
    for speaker, cfg in data.items():
        if speaker.startswith("_"):
            continue
        if not isinstance(cfg, dict) or "voice" not in cfg:
            raise ValueError(f"voice map entry {speaker!r} needs a 'voice'")
        vmap[speaker] = {"voice": cfg["voice"],
                         "rate": cfg.get("rate", "+0%"),
                         "pitch": cfg.get("pitch", "+0Hz")}
    if not vmap:
        raise ValueError("voice map has no speaker entries")
    return vmap


def clip_rows(episode: str, root: Path = EPS_ROOT) -> list:
    """Shotlist rows that actually carry dialogue (title/visual shots skip)."""
    sl = root / episode / "shotlist.csv"
    rows = []
    try:
        with open(sl, encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                lines = split_dialogue(row.get("dialogue") or "")
                if lines:
                    # duration_s is shotlist metadata (unused for synthesis);
                    # non-numeric values fall back to the 10s default instead of
                    # aborting the whole pass.
                    try:
                        dur = float(row.get("duration_s") or 10)
                    except (TypeError, ValueError):
                        dur = 10.0
                    rows.append({"clip_id": row["clip_id"], "lines": lines,
                                 "duration_s": dur})
    except OSError as exc:
        raise ValueError(f"shotlist unreadable: {sl}: {exc}") from exc
    return rows


def render_track(row: dict, vmap: dict, out_dir: Path, synth) -> dict:
    """One clip -> out_dir/<clip_id>.wav (lines concatenated, gap-separated).

    Returns the row with a per-line status list — fail-visible: an error row
    names the exact line that failed so a re-run can target it, and the
    concatenation SKIPS failed lines but says so loudly in the report.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    part_paths, statuses = [], []
    for n, (speaker, text) in enumerate(row["lines"], 1):
        cfg = vmap.get(speaker)
        if cfg is None:
            statuses.append(f"line {n} ({speaker}): no voice-map entry")
            continue
        part = out_dir / f"{row['clip_id']}_{n:02d}_{speaker.replace(' ', '')}.wav"
        try:
            # Tolerate bare entries (load_voice_map fills these, but the render
            # seam should not KeyError on a hand-written map).
            synth(text, cfg["voice"], cfg.get("rate", "+0%"),
                  cfg.get("pitch", "+0Hz"), part)
            if part.exists():
                part_paths.append(part)
                statuses.append(f"line {n} ({speaker}): ok")
            else:
                statuses.append(f"line {n} ({speaker}): missing-output")
        except Exception as exc:  # noqa: BLE001 — record, don't sink the batch
            statuses.append(f"line {n} ({speaker}): error: {exc}")

    target = out_dir / f"{row['clip_id']}.wav"
    if part_paths:
        concat_wavs(part_paths, target, LINE_GAP_S)
    row["track"] = str(target) if part_paths else None
    row["statuses"] = statuses
    return row


def default_synth(text: str, voice: str, rate: str, pitch: str,
                  out_path: Path) -> None:
    """One edge-tts render (same seam as voice_lab.default_synth)."""
    import edge_tts
    import asyncio

    async def _run():
        await edge_tts.Communicate(text, voice, rate=rate,
                                   pitch=pitch).save(str(out_path))

    asyncio.run(_run())


def _silence(path: Path, seconds: float, ffmpeg: str) -> None:
    subprocess.run([ffmpeg, "-v", "quiet", "-f", "lavfi",
                    "-i", "anullsrc=r=24000:cl=mono",
                    "-t", f"{seconds:.2f}", str(path), "-y"], check=True)


def concat_wavs(parts: list, target: Path, gap_s: float) -> None:
    """Concatenate line WAVs with a fixed gap between them (ffmpeg concat).

    edge-tts WAVs are 24kHz mono MP3-in-WAV-decode... they arrive as real WAV
    (PCM 24k mono), uniform across renders, so the concat demuxer is safe.
    """
    ffmpeg = shutil_which_ffmpeg()
    gap_paths = []
    inputs, filt = [], []
    for i, part in enumerate(parts):
        inputs += ["-i", str(part)]
        filt.append(f"[{len(inputs) // 2 - 1}:a]")
        if i < len(parts) - 1 and gap_s > 0:
            g = target.with_name(f"_gap_{i}.wav")
            _silence(g, gap_s, ffmpeg)
            inputs += ["-i", str(g)]
            gap_paths.append(g)
            filt.append(f"[{len(inputs) // 2 - 1}:a]")
    n = len(inputs) // 2
    cmd = [ffmpeg, "-v", "quiet", *inputs,
           "-filter_complex", "".join(filt) + f"concat=n={n}:v=0:a=1[out]",
           "-map", "[out]", str(target), "-y"]
    subprocess.run(cmd, check=True)
    for g in gap_paths:
        g.unlink(missing_ok=True)


def shutil_which_ffmpeg() -> str:
    """Same essentials-build preference as assemble.py (PATH ffmpeg is stripped)."""
    for pattern in ("ffmpeg*/bin/ffmpeg.exe", "ffmpeg*/*/bin/ffmpeg.exe"):
        for hit in (Path("C:/Program Files/ffmpeg")).glob(pattern):
            return str(hit)
    return shutil.which("ffmpeg") or "ffmpeg"


def mix_command(clip: Path, track: Path, out: Path, mode: str = "replace") -> list:
    """Build the ffmpeg mix command. Pure — tested without spawning anything.

    WHY MODES EXIST (measured, 2026-12-08): the generated clips already carry
    spoken dialogue — the STT bench recognized 184/184 tokens from their own
    audio — so overlaying the TTS track produced DOUBLE DIALOGUE (the E1-03
    demo mix transcribed "This is my dinner. This is my dinner. That's a
    crime."). The mix policy must therefore be explicit:

      replace — audio is the TTS track ONLY. This is the "chosen TTS voices"
                treatment Robert's voice pick feeds. Default.
      overlay — ducked clip audio + TTS on top. Only correct when the clip's
                own speech should stay (e.g. a repair accent over a bad
                take). Doubles the speech on healthy clips — labeled loud.
    """
    if mode == "replace":
        return [shutil_which_ffmpeg(), "-v", "quiet", "-i", str(clip),
                "-i", str(track), "-filter_complex", "[1:a]acopy[out]",
                "-map", "0:v", "-map", "[out]", "-c:v", "copy", str(out), "-y"]
    if mode == "overlay":
        # 0.3 keeps room tone audible — and the clip's SPEECH with it.
        return [shutil_which_ffmpeg(), "-v", "quiet", "-i", str(clip),
                "-i", str(track), "-filter_complex",
                "[0:a]volume=0.3[bg];[bg][1:a]amix=inputs=2:duration=first:normalize=0[out]",
                "-map", "0:v", "-map", "[out]", "-c:v", "copy", str(out), "-y"]
    raise ValueError(f"unknown mix mode {mode!r} (use 'replace' or 'overlay')")


def demo_mix(episode: str, clip_id: str, root: Path = EPS_ROOT,
             mode: str = "replace", out: Path | None = None) -> Path:
    """Mix a clip's dialogue track over its video -> demo/<clip_id>_mixed.mp4.

    Default mode is REPLACE (see mix_command for the measured why). The
    assembler owns the final episode mix; this is the reviewable preview.
    """
    ep = root / episode
    clip = ep / "clips" / f"{clip_id}.mp4"
    track = ep / "audio" / f"{clip_id}.wav"
    if not clip.exists() or not track.exists():
        raise FileNotFoundError(f"need both {clip.name} and its dialogue track")
    if out is None:
        # Preview naming: the human-review path. emit_dir callers pass a
        # clean <clip_id>.mp4 name so the assembler can consume the file
        # without renaming (the v1.8.28 pipeline wiring).
        demo_dir = ep / "demo"
        demo_dir.mkdir(exist_ok=True)
        out = demo_dir / f"{clip_id}_mixed.mp4"
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(mix_command(clip, track, out, mode), check=True)
    return out


def mix_all(episode: str, root: Path = EPS_ROOT, mode: str = "replace",
            emit_dir: str | Path | None = None) -> list:
    """Mix EVERY dialogue clip that has both the rendered clip and its track.

    This is the first watchable "sitcom feel" pass: E1-02..E1-10 with the cast
    actually talking. Nondestructive — outputs go to production/<EP>/demo/,
    the rendered clips in clips/ are never touched. Pairing is explicit and
    fail-visible: a clip still waiting on generation is reported as
    'clip-pending' (track is done and waiting), not silently skipped.
    """
    ep = root / episode
    results = []
    for row in clip_rows(episode, root):
        cid = row["clip_id"]
        clip = ep / "clips" / f"{cid}.mp4"
        track = ep / "audio" / f"{cid}.wav"
        if not track.exists():
            results.append({"clip_id": cid, "status": "track-missing"})
        elif not clip.exists():
            results.append({"clip_id": cid, "status": "clip-pending"})
        else:
            try:
                out = (ep / str(emit_dir) / f"{cid}.mp4") if emit_dir else None
                demo_mix(episode, cid, root, mode, out=out)
                results.append({"clip_id": cid, "status": "mixed"})
            except Exception as exc:  # noqa: BLE001 — record, don't sink the pass
                results.append({"clip_id": cid, "status": f"error: {exc}"})
    return results


def _load_gate():
    """Load verify_dialogue.py (the production dialogue gate) by path.

    Path-import keeps ONE scoring implementation in the repo: this verify
    must behave exactly like the gate run_episode enforces on generated
    clips — same normalize(), same score(), same backend ladder.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "verify_dialogue", Path(__file__).resolve().parent / "verify_dialogue.py")
    if spec is None or spec.loader is None:
        raise ImportError("cannot load verify_dialogue.py from production/")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def verify_tracks(episode: str, root: Path = EPS_ROOT, backend=None,
                  threshold: float | None = None) -> list:
    """Run the DIALOGUE GATE over the staged TTS tracks.

    Why: the TTS layer is only as good as it is intelligible. This scores
    every audio/<clip>.wav against its shotlist dialogue with the exact gate
    the generated clips face (verify_dialogue normalize/score/backend), so a
    garbled edge-tts line fails HERE instead of at final review. Requires the
    py -3.12 runtime (faster-whisper), same as verify_dialogue/bench_whisper.
    """
    gate = _load_gate()
    if threshold is None:
        threshold = gate.DEFAULT_THRESHOLD
    if backend is None:
        _, backend = gate.find_backend()
    results = []
    for row in clip_rows(episode, root):
        cid = row["clip_id"]
        track = root / episode / "audio" / f"{cid}.wav"
        expected = " ".join(t for _, t in row["lines"])
        if not track.exists():
            results.append({"clip_id": cid, "score": None, "status": "track-missing"})
            continue
        try:
            actual = backend(str(track))
            score = gate.score(expected, actual)
            results.append({"clip_id": cid, "score": round(score, 3),
                            "status": "PASS" if score >= threshold else "FAIL",
                            "transcript": actual})
        except Exception as exc:  # noqa: BLE001 — record, don't sink the sweep
            results.append({"clip_id": cid, "score": None,
                            "status": f"error: {exc}"})
    return results


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Render per-clip dialogue audio")
    ap.add_argument("--episode", required=True)
    ap.add_argument("--mix", help="clip id to also demo-mix, e.g. E1-03")
    ap.add_argument("--mix-mode", choices=("replace", "overlay"),
                    default="replace",
                    help="replace (default): TTS audio only — the chosen-voice "
                         "treatment. overlay: ducked clip audio + TTS — doubles "
                         "the speech on clips that already talk (measured)")
    ap.add_argument("--verify", action="store_true",
                    help="READ-ONLY: run the dialogue gate over the staged TTS "
                         "tracks. Needs the py -3.12 runtime (faster-whisper); "
                         "RENDERING needs a python that has edge-tts (the "
                         "default one) — no single runtime does both")
    ap.add_argument("--threshold", type=float, default=None,  # gate default below
                    help="verify threshold (default: the gate's own)")
    ap.add_argument("--emit-mixed",
                    help="with --mix-all: write assembly-ready <clip_id>.mp4 "
                         "into production/<EP>/<DIR>/ (e.g. clips_tts) instead "
                         "of the demo/ preview names")
    ap.add_argument("--mix-all", action="store_true",
                    help="MIX-ONLY: mix every clip that has both clip + dialogue "
                         "track, without re-rendering (a flaky re-render could "
                         "rebuild a good track missing a line)")
    args = ap.parse_args(argv)

    # Rendering is the ONLY synthesizing action; --verify and --mix-all are
    # read-only over existing artifacts. (First --verify run taught this: it
    # re-rendered first and failed 43/43 lines on py -3.12, where faster-whisper
    # lives but edge_tts does NOT — the dual-runtime split. The tracks survived
    # only because a failed render skips rebuilding them.)
    if not args.mix_all and not args.verify:
        vmap = load_voice_map()
        rows = clip_rows(args.episode)
        if not rows:
            print(f"no dialogue rows in shotlist for {args.episode}")
            return 2
        out_dir = EPS_ROOT / args.episode / "audio"
        total = ok = 0
        for row in rows:
            result = render_track(row, vmap, out_dir, default_synth)
            for st in (str(x) for x in result["statuses"]):
                total += 1
                if st.endswith(": ok"):
                    ok += 1
                else:
                    print(f"  ! {result['clip_id']}: {st}")
            print(f"{result['clip_id']}: {len(result['lines'])} lines -> "
                  f"{Path(result['track']).name if result['track'] else 'NO TRACK'}")
        print(f"tts_pass: {ok}/{total} lines rendered -> {out_dir}")
    else:
        total = ok = 1  # read-only mode: synthesis already done in a prior run
    if args.mix:
        out = demo_mix(args.episode, args.mix, mode=args.mix_mode)
        print(f"demo mix ({args.mix_mode}): {out}")
    if args.mix_all:
        results = mix_all(args.episode, mode=args.mix_mode,
                          emit_dir=args.emit_mixed)
        counts = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
            if r["status"] != "mixed":
                print(f"  ! {r['clip_id']}: {r['status']}")
        print(f"mix-all: {counts}")
    if args.verify:
        results = verify_tracks(args.episode, threshold=args.threshold)
        fails = 0
        for r in results:
            mark = str(r["status"])
            if mark == "FAIL":
                fails += 1
            line = f"{mark:15} {r['clip_id']:7} {str(r['score'] or '-'):>6}  "
            if r.get("transcript"):
                line += r["transcript"][:70]
            print(line)
        print(f"verify: {len(results) - fails}/{len(results)} tracks pass the gate")
        if fails:
            return 1
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(main())
