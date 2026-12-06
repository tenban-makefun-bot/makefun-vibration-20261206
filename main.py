#!/usr/bin/env python3
"""Vibration trend classifier + onset estimator (make.fun).

Reads one JSON line per case from MAKEFUN_INPUT_DIR (default /input):
{"timestamps": [...], "values": [...]} (elapsed days, amplitudes).
Writes {"label": ..., "onset_time": ...} per case to MAKEFUN_OUTPUT_DIR.

Method (robust, median-based; no fitting to any single case):
- split active vs inactive floor readings by the largest multiplicative gap
  in the lower 60% of sorted values (floor is a near-zero cluster);
- rules A/B/C for insufficient_data (count, span, tail-only departure);
- changepoint scan over median level shifts (step / sustained rise);
- peak-vs-recovery scan for spike_recovery;
- onset = midpoint between the bracketing active readings (or the first
  sustained departure from baseline for gradual rises / spikes).
"""
import json
import os
import sys


def med(a):
    a = sorted(a)
    n = len(a)
    if n == 0:
        return 0.0
    return a[n // 2] if n % 2 else 0.5 * (a[n // 2 - 1] + a[n // 2])


def mad(a, c=None):
    if not a:
        return 0.0
    c = med(a) if c is None else c
    return med([abs(x - c) for x in a])


def med3(a):
    out = []
    n = len(a)
    for i in range(n):
        lo = max(0, i - 1)
        hi = min(n, i + 2)
        out.append(med(a[lo:hi]))
    return out


def active_mask(v):
    """True for active (operating-level) readings, False for floor/inactive."""
    n = len(v)
    s = sorted(v)
    thr = None
    best_ratio = 1.0
    best_i = -1
    for i in range(n - 1):
        if s[i] <= 0:
            continue
        if i + 1 > 0.6 * n:
            break
        r = s[i + 1] / s[i]
        if r > best_ratio:
            best_ratio = r
            best_i = i
    if best_i >= 0 and best_ratio >= 1.5:
        thr = (s[best_i] * s[best_i + 1]) ** 0.5
    out = []
    for x in v:
        if x <= 0.001:
            out.append(False)
        elif thr is not None and x <= thr:
            out.append(False)
        else:
            out.append(True)
    return out


def classify(t, v):
    act = active_mask(v)
    ta = [t[i] for i in range(len(t)) if act[i]]
    va = [v[i] for i in range(len(t)) if act[i]]
    n = len(ta)
    if n < 4:
        return "insufficient_data", None
    # Rule A: fewer than 15 active readings.
    if n < 15:
        return "insufficient_data", None
    # Rule B: active span under 14 days.
    if ta[-1] - ta[0] < 14:
        return "insufficient_data", None
    s = med3(va)
    k = max(6, n // 5)
    base = med(s[:k])
    noise = 1.4826 * mad(s[:max(10, n // 3)], base) + 0.02 * abs(base)
    if noise <= 0:
        noise = 0.02 * abs(base) + 1e-9
    thr_lo = base + 2.0 * (noise - 0.02 * abs(base)) if noise > 0 else base
    # thr for sustained departure: base + 3 * robust sigma of early segment
    sig = 1.4826 * mad(s[:max(10, n // 3)], base)
    thr_hi = base + 3.0 * sig + 0.02 * abs(base)

    # --- changepoint scan: best median level shift (upward only) ---
    cands = []
    for j in range(6, n - 6):
        if ta[j - 1] - ta[0] < 10:
            continue
        if ta[-1] - ta[j] < 14:
            continue
        pre = med(s[:j])
        post = med(s[j:])
        if post <= pre:
            continue
        rel = (post - pre) / pre if pre > 0 else 0.0
        score = (post - pre) / noise
        cands.append((score, rel, j, pre, post))
    best = None
    if cands:
        best = max(cands, key=lambda c: c[0])  # argmax; onset refined by walk-back
    strong = best is not None and best[0] > 1.3 and best[1] > 0.15

    # --- spike scan: mid-series peak with recovery toward baseline ---
    late = med(s[-k:])
    peak = 0.0
    peak_i = -1
    w = 5
    for i in range(n - w + 1):
        m = med(s[i:i + w])
        if m > peak:
            peak = m
            peak_i = i + w // 2
    spike = False
    if base > 0 and peak > base * 1.5 and (late - base) < 0.5 * (peak - base):
        # peak must be in the middle, not at the very start/end
        if 6 <= peak_i <= n - 7:
            spike = True

    if spike:
        onset = walk_back_onset(ta, s, thr_lo, peak_i)
        return "spike_recovery", onset
    if strong:
        _, rel, j, pre, post = best
        # sustained rise vs stable step: compare post thirds
        post_seg = s[j:]
        m = len(post_seg)
        first_third = med(post_seg[:max(1, m // 3)])
        last_third = med(post_seg[-max(1, m // 3):])
        if last_third > first_third * 1.15 and last_third > post:
            # sustained rise: walk back to first sustained departure
            onset = walk_back_onset(ta, s, thr_lo, j)
            return "sustained_rise", onset
        mid = pre + 0.5 * (post - pre)
        onset = walk_back_onset(ta, s, mid, j)
        return "step_stable", onset
    # --- rule C: clear departure only in the last 2-5 elevated readings ---
    for cnt in (2, 3, 4, 5):
        if n - cnt < 6:
            continue
        tail = med(s[-cnt:])
        if tail > base * 1.25:
            mid = 0.5 * (ta[n - cnt - 1] + ta[n - cnt])
            if ta[-1] - mid < 7:
                return "insufficient_data", None
    return "no_change", None


def walk_back_onset(ta, s, thr, limit):
    """First sustained departure at/before index `limit`.

    Walk back from `limit` while smoothed values stay above `thr`; onset is
    the midpoint between the last below-threshold reading and the first
    above-threshold reading of that run.
    """
    i = min(limit, len(s) - 1)
    while i > 0 and s[i] > thr:
        i -= 1
    # i is now the last index at/below thr (or 0); run starts at i+1
    start = i + 1
    if start >= len(ta):
        start = len(ta) - 1
    if start <= 0:
        return float(ta[0])
    return float(0.5 * (ta[start - 1] + ta[start]))


def main():
    in_dir = os.environ.get("MAKEFUN_INPUT_DIR", "/input")
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    os.makedirs(out_dir, exist_ok=True)
    for fn in sorted(os.listdir(in_dir)):
        if not fn.endswith(".in"):
            continue
        with open(os.path.join(in_dir, fn)) as f:
            d = json.load(f)
        label, onset = classify(d["timestamps"], d["values"])
        out = {"label": label, "onset_time": onset}
        with open(os.path.join(out_dir, fn[:-3] + ".out"), "w") as f:
            f.write(json.dumps(out) + "\n")


if __name__ == "__main__":
    main()
