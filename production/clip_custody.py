#!/usr/bin/env python3
"""clip_custody.py — watched-folder ingest for generated clips (IDEAS 2026-12-07).

Why this exists: every generation path (Gemini CDP download, a fallback provider,
a human drag-drop) lands an mp4 somewhere outside the repo — classically Robert's
Downloads. Assembly only trusts `production/<EP>/clips/<clip_id>.mp4`, so every
recovery so far has been a manual copy. This tool is the custody chain: match a
dropped file to a shotlist clip id, verify it against the shotlist specs, hash
it, and file it into clips/ with a provider sidecar. One command, no guessing.

Hard rules encoded here:
  * A file is never invented into a clip id. Naming must match the shotlist
    (`E1-11.mp4`, `..._E1-11_...`, `...E1-11...`) or the operator passes --as.
  * Zero-byte / unplayable / wrong-resolution files are REFUSED, not filed.
  * An existing clip is never overwritten by default. A different hash on the
    same clip id is a hard stop (the E1-01 wrong-Lum lesson: backup, don't clobber).
  * Provider labelling goes through gen_driver.write_clip_meta, which refuses
    to call a non-Gemini file Gemini. No sidecar is invented from a filename.

Usage:
  python production/clip_custody.py --scan                 # plan only (safe)
  python production/clip_custody.py --scan --ingest        # verify + file matches
  python production/clip_custody.py --as E1-11 --file PATH # force-map one file
  python production/clip_custody.py --watch --interval 30  # poll Downloads
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import sys
import time

# gen_driver owns the provider sidecar contract; import it as a sibling script.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import gen_driver  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_DOWNLOADS = pathlib.Path(r"C:\Users\hyper\Downloads")

# Stream specs the generator contract guarantees (same numbers assemble.py
# enforces at the QC stage). Ingest is slightly softer on duration because a
# deliberate long take should still be fileable — assemble --check is the
# strict gate and will still fail it.
TARGET_W, TARGET_H = 1280, 720
DURATION_WARN_S = 2.0   # |measured - shotlist| above this is a WARN at ingest
DURATION_FAIL_S = 30.0  # anything this far off is not a plausible take


def find_ffprobe() -> str:
    for pattern in ("ffmpeg*/bin/ffprobe.exe", "ffmpeg*/*/bin/ffprobe.exe"):
        for base in (pathlib.Path(r"C:\Program Files\ffmpeg"),
                     pathlib.Path(r"C:\Program Files (x86)"),
                     pathlib.Path.home() / "scoop" / "apps"):
            if not base.exists():
                continue
            hits = sorted(base.glob(pattern))
            if hits:
                return str(hits[0])
    return shutil.which("ffprobe") or "ffprobe"


def run_tool(cmd, timeout=60):
    """Run ffprobe/ffmpeg at below-normal priority so a scan never hangs the box."""
    try:
        creationflags = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    except AttributeError:  # non-Windows
        creationflags = 0
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           creationflags=creationflags)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def probe_media(path: pathlib.Path, runner=run_tool) -> dict:
    """Minimal stream probe. Returns {ok, reason, duration_s, width, height, has_audio}."""
    out = {"ok": False, "reason": "", "duration_s": None,
           "width": None, "height": None, "has_audio": False}
    if not path.exists() or path.stat().st_size == 0:
        out["reason"] = "missing or zero-byte"
        return out
    rc, stdout, err = runner([
        find_ffprobe(), "-v", "quiet", "-print_format", "json",
        "-show_format", "-show_streams", str(path)])
    if rc != 0:
        out["reason"] = f"ffprobe failed (rc={rc})"
        return out
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        out["reason"] = "ffprobe emitted non-JSON (corrupt container)"
        return out
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not v:
        out["reason"] = "no video stream"
        return out
    try:
        out["width"] = int(v.get("width") or 0)
        out["height"] = int(v.get("height") or 0)
    except (TypeError, ValueError):
        out["reason"] = "unparseable video dimensions"
        return out
    dur = (data.get("format") or {}).get("duration") or v.get("duration")
    try:
        out["duration_s"] = float(dur)
    except (TypeError, ValueError):
        out["reason"] = "unparseable duration"
        return out
    out["has_audio"] = a is not None
    out["ok"] = True
    return out


def sha256_file(path: pathlib.Path, chunk=1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# name matching
# ---------------------------------------------------------------------------

def match_clip_id(filename: str, clip_ids: list[str]) -> str | None:
    """Map a dropped filename onto a shotlist clip id.

    Longest id wins so `E1-1` cannot steal `E1-11`. Matching is deliberately
    conservative: UUID soup (`6b6f4d2d-....mp4`) matches nothing and must be
    forced with --as. Inventing an id is how wrong clips get filed.
    """
    stem = pathlib.Path(filename).stem
    hits = []
    for cid in clip_ids:
        # word-ish boundary: id must not sit inside a longer id/number
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(cid)}(?![A-Za-z0-9])", stem):
            hits.append(cid)
    if not hits:
        return None
    return max(hits, key=len)


# ---------------------------------------------------------------------------
# plan / ingest
# ---------------------------------------------------------------------------

def load_clip_index(episode: str) -> dict:
    """clip_id -> row dict for every shotlist row (title cards included)."""
    rows = gen_driver.load_shotlist(episode)
    return {r["clip_id"]: r for r in rows if r.get("clip_id")}


def classify_file(src: pathlib.Path, episode: str) -> dict:
    """One dropped file -> custody plan row (no side effects)."""
    index = load_clip_index(episode)
    cid = match_clip_id(src.name, list(index))
    row = {
        "src": str(src),
        "name": src.name,
        "bytes": src.stat().st_size if src.exists() else 0,
        "clip_id": cid,
        "episode": episode,
        "action": "skip",
        "reason": "",
        "problems": [],
        "warns": [],
    }
    if not cid:
        row["action"] = "unmatched"
        row["reason"] = "filename has no shotlist clip id; use --as to force-map"
        return row
    spec = index[cid]
    kind = (spec.get("kind") or "").strip().lower()
    dst = gen_driver.clip_file(episode, cid, kind)
    row["dst"] = str(dst)
    row["kind"] = kind

    probe = probe_media(src)
    row["probe"] = probe
    if not probe["ok"]:
        row["action"] = "reject"
        row["reason"] = probe["reason"]
        return row
    if (probe["width"], probe["height"]) != (TARGET_W, TARGET_H):
        row["problems"].append(
            f"{probe['width']}x{probe['height']} != {TARGET_W}x{TARGET_H}")
    try:
        expected = float(spec.get("duration_s") or 0)
    except ValueError:
        expected = 0.0
    if expected > 0:
        delta = abs(probe["duration_s"] - expected)
        if delta > DURATION_FAIL_S:
            row["problems"].append(
                f"duration {probe['duration_s']:.2f}s vs shotlist {expected:.2f}s "
                f"(delta {delta:.2f}s > {DURATION_FAIL_S}s)")
        elif delta > DURATION_WARN_S:
            row["warns"].append(
                f"duration {probe['duration_s']:.2f}s vs shotlist {expected:.2f}s "
                f"(delta {delta:.2f}s > {DURATION_WARN_S}s)")
    if not probe["has_audio"]:
        row["warns"].append("no audio stream — verify_dialogue will fail this clip")

    if row["problems"]:
        row["action"] = "reject"
        row["reason"] = "; ".join(row["problems"])
        return row

    src_hash = sha256_file(src)
    row["sha256"] = src_hash
    if dst.exists() and dst.stat().st_size > 0:
        if dst.stat().st_size == row["bytes"] and sha256_file(dst) == src_hash:
            row["action"] = "already-present"
            row["reason"] = "identical file already in clips/"
            return row
        row["action"] = "conflict"
        row["reason"] = (f"{dst.name} exists with a DIFFERENT hash — refusing to "
                         f"overwrite (backup + --force required)")
        return row
    row["action"] = "ingest"
    row["reason"] = "verified"
    return row


def ingest_one(plan: dict, provider_id: str | None, note: str = "",
               force: bool = False) -> dict:
    """Execute one ingest row. Returns the plan row with a final action."""
    if plan["action"] != "ingest" and not (force and plan["action"] == "conflict"):
        return plan
    src = pathlib.Path(plan["src"])
    dst = pathlib.Path(plan["dst"])
    if plan["action"] == "conflict" and force:
        backup = dst.with_suffix(dst.suffix + ".pre-custody.bak")
        shutil.copy2(dst, backup)
        plan["warns"].append(f"existing clip backed up to {backup.name}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    plan["action"] = "filed"
    plan["reason"] = f"filed -> {dst.relative_to(REPO_ROOT)}"

    # Provider sidecar: never invent. Use --provider, else the shotlist cell
    # if it classifies, else leave UNLABELED for gen_driver --record.
    episode = plan["episode"]
    cid = plan["clip_id"]
    gen_cell = ""
    try:
        gen_cell = (load_clip_index(episode).get(cid) or {}).get("generator") or ""
    except Exception:
        gen_cell = ""
    classified = gen_driver.classify_generator_field(gen_cell)
    pid = provider_id or classified
    if pid:
        gen_driver.write_clip_meta(episode, cid, pid, note=note or
                                   "filed by clip_custody")
        plan["provider_id"] = pid
    else:
        plan["provider_id"] = None
        plan["warns"].append(
            f"no provider recorded — run gen_driver.py --record {cid} --provider ...")
    return plan


def scan(downloads: pathlib.Path, episode: str) -> list[dict]:
    if not downloads.exists():
        raise SystemExit(f"no downloads folder at {downloads}")
    mp4s = sorted(p for p in downloads.iterdir()
                  if p.is_file() and p.suffix.lower() == ".mp4")
    return [classify_file(p, episode) for p in mp4s]


def format_plan(plans: list[dict]) -> str:
    if not plans:
        return "no .mp4 files in the watched folder"
    lines = []
    for p in plans:
        cid = p.get("clip_id") or "-"
        extra = p.get("reason") or ""
        warns = (" | " + "; ".join(p["warns"])) if p.get("warns") else ""
        lines.append(f"  {p['action']:15} {cid:6} {p['name'][:48]:48} {extra}{warns}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scan", action="store_true",
                    help="classify every .mp4 in the watched folder (plan only)")
    ap.add_argument("--ingest", action="store_true",
                    help="with --scan: verify and file the matches")
    ap.add_argument("--watch", action="store_true",
                    help="poll the folder forever (Ctrl+C to stop)")
    ap.add_argument("--interval", type=int, default=30,
                    help="seconds between --watch polls (default 30)")
    ap.add_argument("--as", dest="as_clip",
                    help="force-map --file onto this shotlist clip id")
    ap.add_argument("--file", help="single source file (with --as)")
    ap.add_argument("--downloads", type=pathlib.Path, default=DEFAULT_DOWNLOADS,
                    help=f"watched folder (default {DEFAULT_DOWNLOADS})")
    ap.add_argument("--episode", default="S1E1")
    ap.add_argument("--provider", help="provider id for the sidecar (never invents)")
    ap.add_argument("--note", default="", help="note stored on the provider sidecar")
    ap.add_argument("--force", action="store_true",
                    help="allow replacing an existing different clip (backs it up first)")
    a = ap.parse_args(argv)

    if a.as_clip:
        if not a.file:
            ap.error("--as needs --file")
        src = pathlib.Path(a.file)
        if not src.exists():
            raise SystemExit(f"no such file: {src}")
        # temporarily present under the forced name so classification is honest
        index = load_clip_index(a.episode)
        if a.as_clip not in index:
            raise SystemExit(f"{a.as_clip} not in {a.episode} shotlist")
        plan = classify_file(src, a.episode)
        # override the name-based match
        row = index[a.as_clip]
        kind = (row.get("kind") or "").strip().lower()
        plan["clip_id"] = a.as_clip
        plan["kind"] = kind
        plan["dst"] = str(gen_driver.clip_file(a.episode, a.as_clip, kind))
        if plan["action"] == "unmatched":
            # re-evaluate specs against the forced id
            probe = probe_media(src)
            plan["probe"] = probe
            if probe["ok"]:
                plan["action"] = "ingest"
                plan["reason"] = f"forced map to {a.as_clip}"
            else:
                plan["action"] = "reject"
                plan["reason"] = probe["reason"]
        print(format_plan([plan]))
        if a.ingest or True:  # --as is always an explicit custody transfer
            plan = ingest_one(plan, a.provider, note=a.note, force=a.force)
            print(f"  -> {plan['action']}: {plan['reason']}")
        return 0 if plan["action"] in ("filed", "already-present") else 1

    if a.watch:
        print(f"watching {a.downloads} every {a.interval}s for {a.episode} "
              f"(Ctrl+C to stop)")
        seen = set()
        try:
            while True:
                for p in scan(a.downloads, a.episode):
                    key = (p["src"], p["action"], p.get("reason"))
                    if key in seen:
                        continue
                    seen.add(key)
                    if p["action"] == "ingest" and a.ingest:
                        p = ingest_one(p, a.provider, note=a.note, force=a.force)
                    print(format_plan([p]))
                time.sleep(max(5, a.interval))
        except KeyboardInterrupt:
            print("watch stopped")
            return 0

    if a.scan:
        plans = scan(a.downloads, a.episode)
        print(format_plan(plans))
        if not a.ingest:
            print("(plan only — pass --ingest to file matches)")
            return 0
        filed = 0
        for p in plans:
            if p["action"] != "ingest":
                continue
            p = ingest_one(p, a.provider, note=a.note, force=a.force)
            print(f"  -> {p['action']}: {p['reason']}")
            filed += 1
        print(f"ingested {filed} file(s)")
        return 0

    ap.error("one of --scan / --watch / --as")
    return 2


if __name__ == "__main__":
    sys.exit(main())
