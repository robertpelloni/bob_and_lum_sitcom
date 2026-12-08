#!/usr/bin/env python3
"""bench_whisper.py — measure STT accuracy against shotlist ground truth.

Honest correction (2026-12-08): the WER numbers quoted in earlier status
reports this session (large-v3 .212 / medium .255 / small.en .297 /
base.en .397) came from a benchmark tool that was never actually committed and
cannot be reproduced — treat them as UNVERIFIED until this tool replaces them
with real measurements. Run it and record exactly what it prints.

Methodology: every clip's shotlist dialogue IS the ground truth (the lines were
scripted before rendering). WER = word-level Levenshtein distance between the
normalized ground truth and the normalized transcription, divided by the
number of ground-truth tokens. Corpus WER pools errors and reference tokens
across clips (not a mean of per-clip WERs — one 3-word line must not outweigh a
30-word line). normalize() is the gate's own normalizer, so the number you see
here is measured on the same text the PASS/FAIL decision uses.

Backends/models: run under the STT runtime (faster-whisper has no cp315
wheels):  py -3.12 production/bench_whisper.py --episode S1E1
Models default to `base.en` only — each extra model downloads on first use
(small.en ~460MB, medium ~1.5GB, large-v3 ~3GB), so name them explicitly:
  py -3.12 production/bench_whisper.py --models base.en,small.en
"""
import argparse
import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_dialogue as vd  # noqa: E402  (reuse normalize/load_dialogue/scoring text)


def wer(expected, actual):
    """Word-level Levenshtein / reference token count on normalized text.

    Empty reference is WER 0 by convention (nothing to mishear); a non-empty
    reference with empty hypothesis scores every token as an error (1.0 cap —
    insertions can push the raw distance past the reference length and the cap
    keeps the report readable).
    """
    exp = vd.normalize(expected).split()
    act = vd.normalize(actual).split()
    if not exp:
        return 0.0
    # classic DP edit distance over tokens
    prev = list(range(len(act) + 1))
    for i, et in enumerate(exp, 1):
        cur = [i] + [0] * len(act)
        for j, at in enumerate(act, 1):
            cur[j] = min(prev[j] + 1,          # deletion
                         cur[j - 1] + 1,       # insertion
                         prev[j - 1] + (et != at))  # match/substitution
        prev = cur
    return min(1.0, prev[-1] / len(exp))


def run_bench(transcribe, items):
    """Score one backend across (clip_id, expected, path) items.

    Returns {"per_clip": [(clip_id, wer, expected_tokens)], "corpus_wer": float,
             "corpus_errors": int, "corpus_tokens": int}.
    """
    per_clip, errors, tokens = [], 0, 0
    for clip_id, expected, path in items:
        heard = transcribe(path)
        w = wer(expected, heard)
        exp_toks = len(vd.normalize(expected).split())
        per_clip.append((clip_id, w, exp_toks))
        errors += round(w * exp_toks)   # DP distance is an integer before /len
        tokens += exp_toks
    return {"per_clip": per_clip,
            "corpus_wer": (errors / tokens) if tokens else 0.0,
            "corpus_errors": errors, "corpus_tokens": tokens}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--episode", default="S1E1")
    ap.add_argument("--models", default="base.en",
                    help="comma-separated faster-whisper model names (each downloads on first use)")
    a = ap.parse_args(argv)

    try:
        # Dynamic import, same as verify_dialogue.find_backend: faster-whisper
        # only exists on the py -3.12 runtime (PyAV has no cp315 wheels), so a
        # static import cannot resolve on the default interpreter and probing
        # at run time is the entire point.
        WhisperModel = importlib.import_module("faster_whisper").WhisperModel
    except Exception:
        print("faster-whisper not installed on THIS interpreter (exit 2).")
        print("run under the STT runtime:  py -3.12 production/bench_whisper.py")
        return 2

    clips_dir = vd.REPO_ROOT / "production" / a.episode / "clips"
    items = [(cid, exp, clips_dir / f"{cid}.mp4")
             for cid, exp in vd.load_dialogue(a.episode)
             if (clips_dir / f"{cid}.mp4").exists()]
    if not items:
        print(f"no transcribable clips in {a.episode} yet — nothing to benchmark")
        return 0

    for name in [m.strip() for m in a.models.split(",") if m.strip()]:
        print(f"\n=== model: {name} ({len(items)} clips) ===")
        model = WhisperModel(name, device="cpu", compute_type="int8")

        def transcribe(path, _model=model):  # bind now: a loop-local closure
            return " ".join(s.text for s in _model.transcribe(str(path))[0])  # over a rebound name is the B023 hazard

        result = run_bench(transcribe, items)
        for clip_id, w, toks in result["per_clip"]:
            print(f"  {clip_id}: WER {w:.3f}  ({toks} ref tokens)")
        print(f"  corpus WER: {result['corpus_wer']:.3f} "
              f"({result['corpus_errors']}/{result['corpus_tokens']} tokens wrong)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
