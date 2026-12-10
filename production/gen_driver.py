#!/usr/bin/env python3
"""gen_driver.py — provider-agnostic generation driver + machine-checked labelling.

Why this exists (IDEAS.md 2026-12-07): the shot list is already structured, so a
provider swap should be a config change, not a rewrite. And the standing rule
"never label non-Gemini output as Gemini" is too important to live only in
someone's memory — every clip carries a provider sidecar, and `--check` fails
when the metadata and the shotlist try to claim Gemini for something that is
not.

Hard rules encoded here:
  * Every present clip has a sidecar at production/<EP>/clips_meta/<id>.json.
  * providers whose `claims_gemini` is False must not say "Gemini"/"Veo" in the
    sidecar label, the note, or the shotlist `generator` cell.
  * A non-empty shotlist `generator` cell must classify to the SAME provider
    the sidecar records (or the check fails on DISAGREE).
  * Title cards are local ffmpeg, not inference output.

Swap the provider:
  edit production/provider_config.json  {"active_provider": "kling"}
  (driver entry must already exist in PROVIDERS; unknown id is a hard stop)

Usage:
  python production/gen_driver.py --check
  python production/gen_driver.py --backfill
  python production/gen_driver.py --record E1-04 --provider gemini-video --note "..."
  python production/gen_driver.py --generate --clip E1-11
  python production/gen_driver.py --inventory
"""
from __future__ import annotations

import argparse
import csv
import datetime as _dt
import json
import pathlib
import re
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
EPS_ROOT = REPO_ROOT / "production"
CONFIG_PATH = EPS_ROOT / "provider_config.json"

# Tokens that mean "this is Gemini/Veo output". Any provider with
# claims_gemini=False must not appear next to these in label-like fields.
GEMINI_CLAIM_RE = re.compile(r"\b(gemini|veo)\b", re.I)

PROVIDERS = {
    "gemini-video": {
        "provider_id": "gemini-video",
        "display_label": 'Google Gemini video (Omni, "Neon")',
        "claims_gemini": True,
        "cli": ["production/gemini_generate.py"],
    },
    "ffmpeg-local": {
        "provider_id": "ffmpeg-local",
        "display_label": "ffmpeg local (no inference)",
        "claims_gemini": False,
        "cli": None,
    },
    "muse-video": {
        "provider_id": "muse-video",
        "display_label": "Muse Video",
        "claims_gemini": False,
        "cli": None,
    },
    "kling": {
        "provider_id": "kling",
        "display_label": "Kling AI",
        "claims_gemini": False,
        "cli": None,
    },
}

DEFAULT_PROVIDER = "gemini-video"


# ---------------------------------------------------------------------------
# paths / shotlist
# ---------------------------------------------------------------------------

def shotlist_path(episode: str) -> pathlib.Path:
    return EPS_ROOT / episode / "shotlist.csv"


def clips_dir(episode: str) -> pathlib.Path:
    return EPS_ROOT / episode / "clips"


def meta_dir(episode: str) -> pathlib.Path:
    return EPS_ROOT / episode / "clips_meta"


def meta_path(episode: str, clip_id: str) -> pathlib.Path:
    return meta_dir(episode) / f"{clip_id}.json"


def clip_file(episode: str, clip_id: str, kind: str = "") -> pathlib.Path:
    """Resolve the on-disk movie for one shotlist row.

    Title cards are NOT under clips/ — assemble/animatic/qc all read
    production/<EP>/title-card.mp4. Resolving them as clips/<id>.mp4 would
    make every title card look missing and unlabeled forever.
    """
    k = (kind or "").strip().lower()
    if k == "title card" or clip_id.endswith("-00"):
        return EPS_ROOT / episode / "title-card.mp4"
    return clips_dir(episode) / f"{clip_id}.mp4"


def load_shotlist(episode: str):
    path = shotlist_path(episode)
    if not path.exists():
        raise SystemExit(f"no shotlist at {path}")
    rows = list(csv.reader(path.read_text(encoding="utf-8").splitlines()))
    hdr = rows[0]
    out = []
    for r in rows[1:]:
        if not r:
            continue
        out.append(dict(zip(hdr, r, strict=False)))
    return out


def episodes() -> list[str]:
    return sorted(p.parent.name for p in EPS_ROOT.glob("*/shotlist.csv"))


# ---------------------------------------------------------------------------
# provider registry / config
# ---------------------------------------------------------------------------

def active_provider_id() -> str:
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise SystemExit(f"unreadable {CONFIG_PATH.name}: {e}") from e
        pid = cfg.get("active_provider") or DEFAULT_PROVIDER
    else:
        pid = DEFAULT_PROVIDER
    if pid not in PROVIDERS:
        raise SystemExit(f"active_provider {pid!r} is not a known provider")
    return pid


def provider(provider_id: str) -> dict:
    try:
        return PROVIDERS[provider_id]
    except KeyError:
        raise SystemExit(
            f"unknown provider {provider_id!r}; known: {sorted(PROVIDERS)}") from None


def claims_gemini_text(text: str | None) -> bool:
    return bool(text) and bool(GEMINI_CLAIM_RE.search(text))


def classify_generator_field(text: str | None) -> str | None:
    """Map a shotlist `generator` free-text cell onto a provider id.

    Returns None when the cell is empty or too vague to trust. Classification
    is keyword-based on purpose: the cell is human prose, and inventing a
    precise parse would hide ambiguity instead of surfacing it.
    """
    if not text or not text.strip():
        return None
    t = text.lower()
    if "gemini" in t or "veo" in t:
        return "gemini-video"
    if "muse" in t:
        return "muse-video"
    if "kling" in t:
        return "kling"
    if "ffmpeg" in t or "no inference" in t or "local" in t:
        return "ffmpeg-local"
    return None


# ---------------------------------------------------------------------------
# sidecar metadata
# ---------------------------------------------------------------------------

def read_clip_meta(episode: str, clip_id: str) -> dict | None:
    p = meta_path(episode, clip_id)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def write_clip_meta(episode: str, clip_id: str, provider_id: str,
                    note: str = "", file_name: str | None = None) -> pathlib.Path:
    """Write the provider sidecar. Refuses a Gemini claim on a non-Gemini provider.

    That refusal is the machine half of the labelling rule: a caller cannot
    even record "Gemini" for Muse/Kling/etc. without this raising.
    """
    prov = provider(provider_id)
    label = prov["display_label"]
    # The note is label-like surface too — a note that says "Gemini output"
    # on a Muse clip is exactly the mislabel this whole module exists to stop.
    if not prov["claims_gemini"] and claims_gemini_text(f"{label} {note}"):
        raise ValueError(
            f"refusing to label {clip_id} as Gemini/Veo when provider is "
            f"{provider_id!r} (claims_gemini=False)")
    clip_mp4 = clip_file(episode, clip_id)
    if file_name is None:
        try:
            file_name = clip_mp4.relative_to(EPS_ROOT / episode).as_posix()
        except ValueError:
            file_name = clip_mp4.name
    meta = {
        "clip_id": clip_id,
        "episode": episode,
        "provider_id": provider_id,
        "provider_label": label,
        "claims_gemini": prov["claims_gemini"],
        "file": file_name,
        "bytes": clip_mp4.stat().st_size if clip_mp4.exists() else 0,
        "recorded_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if note:
        meta["note"] = note
    path = meta_path(episode, clip_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# label audit (the machine check)
# ---------------------------------------------------------------------------

def check_labels(episode: str | None = None) -> list[dict]:
    """Return label issues. Empty list == the labelling rule holds.

    Each issue: {"episode", "clip_id", "code", "detail"}. Codes:
      UNLABELED     present clip with no sidecar
      BAD_META      sidecar missing/unknown fields
      UNKNOWN_PROVIDER
      MISLABEL      non-Gemini provider claiming Gemini/Veo in label/note/shotlist
      DISAGREE      shotlist generator classifies to a different provider
      STALE_META    sidecar for a clip that is not present (size 0 / missing)
    """
    issues = []
    for ep in ([episode] if episode else episodes()):
        rows = load_shotlist(ep)
        for row in rows:
            cid = row.get("clip_id") or row.get("clip id") or (row.get("clipid"))
            if not cid:
                # tolerate a shotlist whose first column is unnamed
                cid = next(iter(row.values()), None)
            if not cid:
                continue
            kind = (row.get("kind") or "").strip().lower()
            gen_cell = row.get("generator") or ""
            mp4 = clip_file(ep, cid, kind)
            present = mp4.exists() and mp4.stat().st_size > 0
            meta = read_clip_meta(ep, cid)

            if not present:
                if meta:
                    issues.append({"episode": ep, "clip_id": cid, "code": "STALE_META",
                                   "detail": "sidecar exists but clip is missing/zero-byte"})
                continue

            if not meta:
                # Title cards are expected to be local; still label them so the
                # inventory never has holes. Treat as UNLABELED either way —
                # backfill handles the ffmpeg-local case in one pass.
                issues.append({"episode": ep, "clip_id": cid, "code": "UNLABELED",
                               "detail": f"present clip has no clips_meta/{cid}.json"})
                continue

            pid = meta.get("provider_id")
            if not pid or pid not in PROVIDERS:
                issues.append({"episode": ep, "clip_id": cid, "code": "UNKNOWN_PROVIDER",
                               "detail": f"provider_id={pid!r}"})
                continue

            prov = PROVIDERS[pid]
            label_blob = " ".join(str(meta.get(k, "")) for k in
                                  ("provider_label", "note", "file"))
            shot_blob = gen_cell
            if not prov["claims_gemini"]:
                if claims_gemini_text(label_blob):
                    issues.append({
                        "episode": ep, "clip_id": cid, "code": "MISLABEL",
                        "detail": f"provider {pid} does not claim Gemini but meta does: {label_blob!r}"})
                if claims_gemini_text(shot_blob):
                    issues.append({
                        "episode": ep, "clip_id": cid, "code": "MISLABEL",
                        "detail": f"provider {pid} does not claim Gemini but shotlist does: {shot_blob!r}"})
            if meta.get("provider_id") != pid:  # defensive; same key
                pass
            if claims_gemini_text(label_blob) != prov["claims_gemini"] and prov["claims_gemini"]:
                # claims_gemini=True but no Gemini token anywhere is fine
                # (display_label already carries it for gemini-video).
                pass

            classified = classify_generator_field(gen_cell)
            if classified and classified != pid:
                issues.append({
                    "episode": ep, "clip_id": cid, "code": "DISAGREE",
                    "detail": f"shotlist generator classifies as {classified!r} but sidecar says {pid!r}"})

            if kind == "title card" and pid != "ffmpeg-local":
                # Not a hard labelling violation of the Gemini rule, but a
                # title card recorded as an inference provider is nonsense.
                issues.append({
                    "episode": ep, "clip_id": cid, "code": "DISAGREE",
                    "detail": f"title card recorded as {pid!r}, expected ffmpeg-local"})
    return issues


def backfill(episode: str | None = None, verbose: bool = True) -> list[str]:
    """Write sidecars from the shotlist `generator` cell when it classifies.

    Present clips whose generator cell is empty or unclassifiable are LEFT
    UNLABELED — inventing a provider is exactly the mislabel this module
    exists to prevent. Record those by hand with --record.
    """
    written = []
    for ep in ([episode] if episode else episodes()):
        for row in load_shotlist(ep):
            cid = row.get("clip_id")
            if not cid:
                continue
            mp4 = clip_file(ep, cid, row.get("kind") or "")
            if not (mp4.exists() and mp4.stat().st_size > 0):
                continue
            if read_clip_meta(ep, cid):
                continue
            classified = classify_generator_field(row.get("generator"))
            if not classified:
                if verbose:
                    print(f"  skip    {cid}  (generator cell empty/unclassified; use --record)")
                continue
            note = "backfilled from shotlist generator cell"
            write_clip_meta(ep, cid, classified, note=note)
            written.append(f"{ep}/{cid}")
            if verbose:
                print(f"  wrote   {ep}/{cid}  -> {classified}")
    return written


def record(clip_ids: list[str], provider_id: str, episode: str = "S1E1",
           note: str = "") -> list[pathlib.Path]:
    prov = provider(provider_id)
    if not prov["claims_gemini"] and claims_gemini_text(note):
        raise ValueError("note claims Gemini/Veo for a non-Gemini provider")
    out = []
    for cid in clip_ids:
        out.append(write_clip_meta(episode, cid, provider_id, note=note))
    return out


# ---------------------------------------------------------------------------
# generation dispatch
# ---------------------------------------------------------------------------

class GeminiDriver:
    """Dispatch to production/gemini_generate.py (its own process; asyncio stays there)."""
    provider_id = "gemini-video"

    def generate(self, clip_id: str, episode: str) -> pathlib.Path:
        prov = provider(self.provider_id)
        if not prov["cli"]:
            raise RuntimeError(f"provider {self.provider_id} has no CLI")
        r = subprocess.run(
            [sys.executable, str(REPO_ROOT / prov["cli"][0]),
             "--clip", clip_id, "--episode", episode],
            cwd=str(REPO_ROOT))
        if r.returncode != 0:
            raise RuntimeError(f"{prov['cli'][0]} failed for {clip_id} (exit {r.returncode})")
        dst = clip_file(episode, clip_id)
        if not dst.exists() or dst.stat().st_size == 0:
            raise RuntimeError(f"{clip_id} was not filed as {dst}")
        write_clip_meta(episode, clip_id, self.provider_id,
                        note="written by gen_driver generate")
        return dst


DRIVER_CLASSES = {
    "gemini-video": GeminiDriver,
    # Future providers register here; the labelling check does not care which
    # driver produced the bytes, only that the sidecar tells the truth.
}


def get_driver(provider_id: str | None = None) -> GeminiDriver:
    pid = provider_id or active_provider_id()
    provider(pid)  # hard-stop on unknown
    cls = DRIVER_CLASSES.get(pid)
    if cls is None:
        raise SystemExit(
            f"provider {pid!r} is registered for labelling but has no driver yet; "
            f"implement DRIVER_CLASSES[{pid!r}] before generating with it")
    return cls()


def generate_missing(episode: str, provider_id: str | None = None) -> tuple[list[str], list[str]]:
    """Generate missing non-title clips via the active driver. Returns (ok, failed)."""
    driver = get_driver(provider_id)
    ok, failed = [], []
    for row in load_shotlist(episode):
        cid = row.get("clip_id")
        if not cid:
            continue
        if (row.get("kind") or "").strip().lower() == "title card":
            continue
        tail = cid.rsplit("-", 1)[-1]
        if not tail.isdigit():
            continue
        mp4 = clip_file(episode, cid, row.get("kind") or "")
        if mp4.exists() and mp4.stat().st_size > 0:
            continue
        print(f"generate {cid} via {driver.provider_id} ...")
        try:
            driver.generate(cid, episode)
            ok.append(cid)
        except Exception as e:  # keep the batch going; report per clip
            print(f"  !! {cid} FAILED: {e}")
            failed.append(cid)
    return ok, failed


def inventory(episode: str) -> list[dict]:
    rows = []
    for row in load_shotlist(episode):
        cid = row.get("clip_id")
        if not cid:
            continue
        mp4 = clip_file(episode, cid, row.get("kind") or "")
        meta = read_clip_meta(episode, cid)
        rows.append({
            "clip_id": cid,
            "kind": row.get("kind"),
            "present": mp4.exists() and mp4.stat().st_size > 0,
            "bytes": mp4.stat().st_size if mp4.exists() else 0,
            "provider_id": (meta or {}).get("provider_id"),
            "shotlist_generator": row.get("generator") or "",
        })
    return rows


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true",
                    help="audit provider labelling; exit 1 on any issue")
    ap.add_argument("--backfill", action="store_true",
                    help="write sidecars from classifiable shotlist generator cells")
    ap.add_argument("--record", help="comma-separated clip ids to record by hand")
    ap.add_argument("--provider", help="provider id for --record/--generate")
    ap.add_argument("--note", default="", help="note stored on --record sidecars")
    ap.add_argument("--generate", action="store_true",
                    help="drive missing clips through the active provider driver")
    ap.add_argument("--clip", help="single clip id for --generate")
    ap.add_argument("--inventory", action="store_true",
                    help="per-clip present/provider table")
    ap.add_argument("--episode", help="limit to one episode (default: all)")
    a = ap.parse_args(argv)

    if a.check:
        issues = check_labels(a.episode)
        if not issues:
            n = 0
            for ep in ([a.episode] if a.episode else episodes()):
                n += sum(1 for r in inventory(ep) if r["present"] and r["provider_id"])
            print(f"CHECK PASS: provider labelling holds on {n} labelled clips")
            return 0
        for i in issues:
            print(f"  {i['code']:16} {i['episode']}/{i['clip_id']}: {i['detail']}")
        print(f"CHECK FAIL: {len(issues)} issue(s)")
        return 1

    if a.backfill:
        written = backfill(a.episode)
        print(f"backfill wrote {len(written)} sidecar(s)")
        return 0

    if a.record:
        if not a.provider:
            ap.error("--record needs --provider")
        ids = [x.strip() for x in a.record.split(",") if x.strip()]
        try:
            paths = record(ids, a.provider, episode=a.episode or "S1E1", note=a.note)
        except ValueError as e:
            print(f"REFUSED: {e}")
            return 1
        for p in paths:
            print(f"  recorded {p.relative_to(REPO_ROOT)}")
        return 0

    if a.generate:
        if a.clip:
            driver = get_driver(a.provider)
            try:
                dst = driver.generate(a.clip, a.episode or "S1E1")
            except Exception as e:
                print(f"!! {a.clip} FAILED: {e}")
                return 1
            print(f"  saved -> {dst.relative_to(REPO_ROOT)}")
            return 0
        ok, failed = generate_missing(a.episode or "S1E1", a.provider)
        print(f"generated {len(ok)} ok, {len(failed)} failed")
        return 1 if failed else 0

    if a.inventory:
        for ep in ([a.episode] if a.episode else episodes()):
            print(f"== {ep}  (active_provider={active_provider_id()})")
            for r in inventory(ep):
                flag = "ok  " if r["present"] else "MISS"
                print(f"  {flag} {r['clip_id']:6} {r['provider_id'] or '-':14} "
                      f"{r['bytes'] / 1e6:6.2f}MB  gen={r['shotlist_generator'][:40]!r}")
        return 0

    ap.error("one of --check / --backfill / --record / --generate / --inventory")
    return 2


if __name__ == "__main__":
    sys.exit(main())
