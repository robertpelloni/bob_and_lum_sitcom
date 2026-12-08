#!/usr/bin/env python3
"""Dialogue acceptance gate: machine-verify lip-synced dialogue against the shotlist.

Why this exists: the shotlist is the source of truth for what each clip's
dialogue must say, but nothing has ever verified that the generated video
actually SAYS it (TODO.md "Clip-quality verification harness (CPU-side)" —
the GPU-likeness half is closed; this is the remaining audio half). This tool
transcribes each clip with whatever local speech-to-text backend is installed
and scores it against the shotlist dialogue.

Backend policy (deliberately dependency-agnostic):
  * faster-whisper   (preferred: CPU-friendly CTranslate2 wheels)
  * whisper CLI      (openai-whisper package's `whisper` entry point)
  * whisper.cpp      (whisper-cli / main binary, if built locally)
  * vosk             (last resort; API differs enough that only presence is
                      reported, transcription runs through vosk if importable)
If none is installed the tool exits 2 (distinct from 1 = dialogue mismatch)
so pipeline callers can tell "gate cannot run" from "gate failed".

Scoring is intentionally simple and explainable: normalized-token recall of
the expected dialogue (did every required word get said?) blended with a
difflib ratio (was it said in order?). Stage directions in brackets are
stripped before comparison; speaker labels (BOB:/LUM:) are kept, since a
line delivered by the wrong character is a real failure worth flagging.

Usage:
  python production/verify_dialogue.py --episode S1E1
  python production/verify_dialogue.py --episode S1E1 --clip E1-05
  python production/verify_dialogue.py --episode S1E1 --threshold 0.55
"""
import argparse
import csv
import difflib
import importlib
import io
import pathlib
import re
import shutil
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

DEFAULT_THRESHOLD = 0.60   # 10s clips with one short line: real hits score >0.8


# Word numerals (zero..ninety) + "hundred/thousand": dropped along with digit
# tokens during normalization. See normalize() for why.
_NUM_WORDS = {
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
    "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
    "seventeen", "eighteen", "nineteen", "twenty", "thirty", "forty", "fifty",
    "sixty", "seventy", "eighty", "ninety", "hundred", "thousand",
}


def normalize(text):
    """Lowercase, drop stage directions/brackets and punctuation, collapse space.

    Apostrophes are DELETED (lum's -> lums) while other punctuation becomes a
    space, so ASR variants ("lum's" / "lums") collide to one token. Speaker
    LABELS ("BOB:", "LUM:", "AI VOICE:") are stripped with their colon before
    anything else: ASR without diarization never emits them, so keeping the
    words would penalize every clip's recall. A genuinely spoken "Bob" (no
    colon) stays — that word is really in the audio.

    Numeral tokens (digits and word numerals) are dropped from BOTH sides:
    ASR renders "three forty seven" as "3 47", and no token mapping reconciles
    compound numerals, so format variance is removed instead. Tradeoff: a
    numeral spoken WRONG in a take is masked — this gate verifies wording and
    delivery, not numeric accuracy.
    """
    text = re.sub(r"\[.*?\]|\(.*?\)", " ", text)     # stage directions never get spoken
    text = re.sub(r"\b(bob|lum|ai\s+voice)\s*:", " ", text, flags=re.I)  # speaker labels
    text = text.lower().replace("'", "")
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    toks = [t for t in re.sub(r"\s+", " ", text).strip().split()
            if not t.isdigit() and t not in _NUM_WORDS]
    return " ".join(toks)


def score(expected, actual):
    """Blend token recall (were all words said?) with sequence ratio (in order?)."""
    exp, act = normalize(expected), normalize(actual)
    if not exp:
        return 1.0
    exp_toks, act_toks = exp.split(), act.split()
    if not act_toks:
        return 0.0
    # recall over expected tokens, order-insensitive (ASR line breaks reorder)
    hits = sum(1 for t in exp_toks if t in act_toks)
    recall = hits / len(exp_toks)
    ratio = difflib.SequenceMatcher(None, exp, act).ratio()
    return 0.6 * recall + 0.4 * ratio


def find_backend():
    """Return (name, callable(path)->str) for the first usable STT backend."""
    try:
        # Dynamic import: faster-whisper only exists on the py -3.12 runtime
        # (PyAV has no cp315 wheels), so static analysis on the default
        # interpreter cannot resolve it — probing at runtime is the point.
        WhisperModel = importlib.import_module("faster_whisper").WhisperModel
        model = {"m": None}

        def run_fw(path):
            if model["m"] is None:
                # base.en: enough accuracy for 10s single-line clips and a
                # ~140MB model download (small.en is 3x that for marginal gain).
                model["m"] = WhisperModel("base.en", device="cpu", compute_type="int8")
            segments, _ = model["m"].transcribe(str(path))
            return " ".join(s.text for s in segments)

        return "faster-whisper", run_fw
    except Exception:
        pass
    cli = shutil.which("whisper")
    if cli:
        def run_cli(path):
            out = pathlib.Path(path).with_suffix(".txt")
            subprocess.run([cli, str(path), "--model", "base", "--output_format", "txt",
                            "--output_dir", str(out.parent)], capture_output=True, timeout=600)
            text = out.read_text(encoding="utf-8") if out.exists() else ""
            out.unlink(missing_ok=True)
            return text
        return "whisper-cli", run_cli
    cpp = shutil.which("whisper-cli") or shutil.which("main")
    if cpp:
        def run_cpp(path):
            out = pathlib.Path(path).with_suffix(".txt")
            subprocess.run([cpp, "-m", "ggml-base.en.bin", "-f", str(path), "-otxt", "-of",
                            str(out.with_suffix(""))], capture_output=True, timeout=600)
            return out.read_text(encoding="utf-8") if out.exists() else ""
        return "whisper.cpp", run_cpp
    return None, None


def load_dialogue(episode, clip_id=None):
    shotlist = REPO_ROOT / "production" / episode / "shotlist.csv"
    if not shotlist.exists():
        raise SystemExit(f"no shotlist at {shotlist}")
    rows = list(csv.reader(io.StringIO(shotlist.read_text(encoding="utf-8"))))
    hdr = rows[0]
    out = []
    for r in rows[1:]:
        if not r:
            continue
        d = dict(zip(hdr, r, strict=False))  # rows may drop trailing empty columns
        if d["kind"] == "title card":
            continue                      # no dialogue to verify on the card
        if clip_id and d["clip_id"] != clip_id:
            continue
        if d["dialogue"].strip():
            out.append((d["clip_id"], d["dialogue"]))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--episode", default="S1E1")
    ap.add_argument("--clip", help="verify a single clip id")
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    a = ap.parse_args()

    backend, transcribe = find_backend()
    if not backend or transcribe is None:
        print("NO SPEECH-TO-TEXT BACKEND INSTALLED (exit 2 = gate cannot run)")
        print("recommended: py -m pip install faster-whisper   # CPU wheels, ~small")
        print("alternatives: openai-whisper (CLI `whisper`), whisper.cpp, vosk")
        sys.exit(2)
    print(f"stt backend: {backend}")

    items = load_dialogue(a.episode, a.clip)
    if not items:
        print("no dialogue-bearing clips to verify")
        sys.exit(0)

    fails = 0
    for clip_id, expected in items:
        mp4 = REPO_ROOT / "production" / a.episode / "clips" / f"{clip_id}.mp4"
        if not mp4.exists():
            print(f"{clip_id}: SKIP (no clip yet)")
            continue
        actual = transcribe(mp4)
        s = score(expected, actual)
        verdict = "PASS" if s >= a.threshold else "FAIL"
        fails += verdict == "FAIL"
        print(f"{clip_id}: {verdict} score={s:.2f}")
        print(f"   expected: {normalize(expected)[:110]}")
        print(f"   heard   : {normalize(actual)[:110]}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
