#!/usr/bin/env python3
"""Train a tiny, 100% rotation-invariant on-device double-pinch classifier
from real 9-axis SM-R870 wrist recordings and export pure Kotlin code.

Usage:
  python scripts/watch/train_pinch_ml.py \
    --csv path/to/pinch_dataset.csv \
    --out-kt mobile/android/wear/src/main/java/ru/sakura/mobile/wear/PinchMlModel.kt
"""
from __future__ import annotations

import argparse
import collections
import csv
import math
from pathlib import Path
from typing import List, Tuple

import numpy as np

WIN = 64  # ~640 ms @ 100 Hz
SKIP_START_MS = 500.0
MIN_PEAK_TRIGGER = 1.8  # minimum max(|a|) in window to even evaluate ML


def load_sessions(csv_path: Path):
    by_key = collections.defaultdict(list)
    with csv_path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            by_key[(row["session"], row["label"])].append([
                float(row["t_ms"]),
                float(row["ax"]), float(row["ay"]), float(row["az"]),
                float(row["gx"]), float(row["gy"]), float(row["gz"]),
                float(row["grx"]), float(row["gry"]), float(row["grz"]),
            ])
    sessions = []
    for (sid, label), rows in sorted(by_key.items()):
        arr = np.asarray(rows, dtype=np.float32)
        t = arr[:, 0] - arr[0, 0]
        keep = t >= SKIP_START_MS
        arr = arr[keep]
        t = arr[:, 0] - arr[0, 0]
        sessions.append((sid, label, t, arr[:, 1:4], arr[:, 4:7], arr[:, 7:10]))
    return sessions


def find_pinch_centers(t: np.ndarray, a: np.ndarray, g: np.ndarray) -> List[Tuple[int, int, int]]:
    """Locate (p1_idx, p2_idx, center_idx) for clean double-pinch pairs inside a pinch session."""
    am = np.linalg.norm(a, axis=1)
    # Candidate peaks separated by >= 140 ms with |a| >= 1.8
    peaks = []
    for i in range(1, len(am) - 1):
        if am[i] >= 1.8 and am[i] >= am[i - 1] and am[i] >= am[i + 1]:
            if not peaks or (t[i] - t[peaks[-1]]) >= 140.0:
                peaks.append(i)
            elif am[i] > am[peaks[-1]]:
                peaks[-1] = i

    pairs = []
    k = 0
    while k < len(peaks) - 1:
        i1 = peaks[k]
        i2 = peaks[k + 1]
        gap = float(t[i2] - t[i1])
        # Real double pinch pairs have peak gap ~160..420 ms and moderate gyro
        if 150.0 <= gap <= 430.0:
            gm_seg = np.linalg.norm(g[i1:i2 + 1], axis=1)
            if float(gm_seg.max()) <= 3.0 and float(gm_seg.mean()) <= 1.8:
                # Place window so P1 sits around sample ~16 and P2 around ~38..42
                start = max(0, i1 - 14)
                if start + WIN <= len(am):
                    pairs.append((i1, i2, start))
                k += 2
                # Skip a trailing release-rebound peak if right after P2 (<230ms)
                while k < len(peaks) and (t[peaks[k]] - t[i2]) < 260.0:
                    k += 1
                continue
        k += 1
    return pairs


def extract_features(a: np.ndarray, g: np.ndarray) -> np.ndarray:
    """Compute 34 rotation-invariant, zero-gravity features from a (64, 3) accel + gyro window.
    Keep exact math in sync with PinchMlModel.kt!
    """
    n = WIN
    am = np.empty(n, dtype=np.float32)
    gm = np.empty(n, dtype=np.float32)
    jerk = np.empty(n, dtype=np.float32)
    for i in range(n):
        ax, ay, az = float(a[i, 0]), float(a[i, 1]), float(a[i, 2])
        gx, gy, gz = float(g[i, 0]), float(g[i, 1]), float(g[i, 2])
        am[i] = math.sqrt(ax * ax + ay * ay + az * az)
        gm[i] = math.sqrt(gx * gx + gy * gy + gz * gz)
        if i == 0:
            jerk[i] = 0.0
        else:
            dx = ax - float(a[i - 1, 0])
            dy = ay - float(a[i - 1, 1])
            dz = az - float(a[i - 1, 2])
            jerk[i] = math.sqrt(dx * dx + dy * dy + dz * dz)

    # Global stats
    max_a = float(am.max())
    mean_a = float(am.mean())
    std_a = float(am.std())
    max_g = float(gm.max())
    mean_g = float(gm.mean())
    std_g = float(gm.std())
    max_j = float(jerk.max())
    mean_j = float(jerk.mean())

    # 8-bin temporal envelope (each bin = 8 samples = 80ms)
    bin_a = np.empty(8, dtype=np.float32)
    bin_g = np.empty(8, dtype=np.float32)
    inv_ma = 1.0 / (max_a + 1e-4)
    for b in range(8):
        s = b * 8
        bin_a[b] = float(am[s:s + 8].max()) * inv_ma
        bin_g[b] = float(gm[s:s + 8].mean())

    # Locate P1 in [6..26] and P2 in [p1+12..52]
    p1_i = 6
    p1_v = -1.0
    for i in range(6, 27):
        if am[i] > p1_v:
            p1_v = float(am[i])
            p1_i = i

    p2_start = min(50, p1_i + 12)
    p2_i = p2_start
    p2_v = -1.0
    for i in range(p2_start, 53):
        if am[i] > p2_v:
            p2_v = float(am[i])
            p2_i = i

    # Local sharpness around P1 and P2 (ratio of peak to 5-sample neighborhood mean)
    def local_mean(arr, c, r=4):
        lo = max(0, c - r)
        hi = min(n, c + r + 1)
        return float(arr[lo:hi].mean())

    p1_sharp = p1_v / (local_mean(am, p1_i, 4) + 0.1)
    p2_sharp = p2_v / (local_mean(am, p2_i, 4) + 0.1)

    # Trough between P1 and P2 (skipping 3 samples right next to each peak)
    t_lo = min(n - 1, p1_i + 4)
    t_hi = max(t_lo + 1, p2_i - 3)
    trough = float(am[t_lo:t_hi].min())
    mid_mean_a = float(am[t_lo:t_hi].mean())
    mid_mean_g = float(gm[t_lo:t_hi].mean())

    # Quiet flanks before P1 and after release
    pre_hi = max(4, p1_i - 5)
    pre_a = float(am[:pre_hi].mean())
    pre_g = float(gm[:pre_hi].max())
    post_a = float(am[56:].mean())

    # Rotation-invariant 3D vector alignment between P1 and P2
    p1_dot = float(a[p1_i, 0] * a[p2_i, 0] + a[p1_i, 1] * a[p2_i, 1] + a[p1_i, 2] * a[p2_i, 2])
    p12_cos_signed = p1_dot / (p1_v * p2_v + 1e-4)
    p12_cos_abs = abs(p12_cos_signed)

    # Local gyro around P1 and P2
    p1_g = local_mean(gm, p1_i, 2)
    p2_g = local_mean(gm, p2_i, 2)

    # Peak ratio & gap
    pmin = min(p1_v, p2_v)
    pmax = max(p1_v, p2_v)
    p_ratio = pmin / (pmax + 0.1)
    trough_ratio = trough / (pmin + 0.1)
    gap_norm = (p2_i - p1_i) / 64.0

    # Duty cycle: fraction of samples >= 1.5 m/s^2 and >= 0.45 * max_a
    cnt_high = int((am >= 1.5).sum())
    cnt_rel = int((am >= 0.45 * max_a).sum())
    duty_high = cnt_high / 64.0
    duty_rel = cnt_rel / 64.0

    # Release rebound after P2 (10..20 samples later)
    r_lo = min(n - 2, p2_i + 10)
    r_hi = min(n, p2_i + 22)
    reb_v = float(am[r_lo:r_hi].max()) if r_hi > r_lo else 0.0
    reb_ratio = reb_v / (pmin + 0.1)

    feats = [
        # Envelope (8)
        float(bin_a[0]), float(bin_a[1]), float(bin_a[2]), float(bin_a[3]),
        float(bin_a[4]), float(bin_a[5]), float(bin_a[6]), float(bin_a[7]),
        # Global accel/gyro/jerk (9)
        min(max_a, 15.0) / 10.0,
        min(mean_a, 8.0) / 4.0,
        min(std_a, 6.0) / 3.0,
        min(max_g, 12.0) / 6.0,
        min(mean_g, 8.0) / 4.0,
        min(std_g, 5.0) / 2.5,
        min(max_a / (max_g + 0.2), 20.0) / 10.0,
        min(mean_a / (mean_g + 0.1), 15.0) / 8.0,
        min(max_j / (mean_a + 0.2), 15.0) / 8.0,
        # Peak pair shape & rotation-invariant direction (15)
        min(p1_v, 12.0) / 6.0,
        min(p2_v, 12.0) / 6.0,
        p_ratio,
        trough_ratio,
        gap_norm,
        p1_sharp / 3.0,
        p2_sharp / 3.0,
        min(pre_a, 5.0) / 2.5,
        min(pre_g, 6.0) / 3.0,
        min(mid_mean_a, 6.0) / 3.0,
        min(mid_mean_g, 6.0) / 3.0,
        min(post_a, 5.0) / 2.5,
        p12_cos_abs,
        p12_cos_signed,
        min(p1_g, 6.0) / 3.0,
        min(p2_g, 6.0) / 3.0,
        # Duty & rebound (4)
        duty_high,
        duty_rel,
        min(reb_ratio, 2.0),
        min(mean_j, 5.0) / 2.5,
    ]
    return np.asarray(feats, dtype=np.float32)


def passes_physical_gate(f: np.ndarray) -> bool:
    """Hard physical pre-gate derived from all 44 real SM-R870 double pinches.
    Eliminates rest tremor, single impulses, continuous haptic buzz, and big wrist waves.
    Keep exact math in sync with PinchMlModel.kt!
    """
    max_g = float(f[11]) * 6.0
    p1_v = float(f[17]) * 6.0
    p2_v = float(f[18]) * 6.0
    p_ratio = float(f[19])
    trough_r = float(f[20])
    gap = float(f[21]) * 64.0
    p1_sh = float(f[22]) * 3.0
    p2_sh = float(f[23]) * 3.0
    pre_a = float(f[24]) * 2.5
    p1_g = float(f[31]) * 3.0
    p2_g = float(f[32]) * 3.0
    duty_rel = float(f[34])
    return (
        p1_v >= 1.90
        and p2_v >= 1.45
        and p_ratio >= 0.35
        and trough_r <= 0.45
        and 12.0 <= gap <= 36.0
        and p1_g >= 0.16
        and p2_g >= 0.18
        and max_g <= 3.50
        and duty_rel <= 0.42
        and p1_sh >= 1.10
        and p2_sh >= 1.05
        and pre_a <= 1.60
    )


def build_synthetic_hard_negatives(rng: np.random.Generator, real_pos_windows: List[Tuple[np.ndarray, np.ndarray]]):
    """Add realistic non-pinch edge cases missing from a 20s desk recording:
    haptic motor buzz, single-pinch halves, tiny low-gyro bumps, and low-gyro chatter.
    """
    negs = []
    t = np.arange(WIN, dtype=np.float32)

    # 1. Single real pinch halves (zero out Peak 2 or Peak 1)
    for pa, pg in real_pos_windows:
        a1 = pa.copy()
        a1[27:] = rng.normal(0, 0.14, a1[27:].shape).astype(np.float32)
        g1 = pg.copy()
        g1[27:] = rng.normal(0, 0.08, g1[27:].shape).astype(np.float32)
        negs.append(extract_features(a1, g1))
        a2 = pa.copy()
        a2[:27] = rng.normal(0, 0.14, a2[:27].shape).astype(np.float32)
        g2 = pg.copy()
        g2[:27] = rng.normal(0, 0.08, g2[:27].shape).astype(np.float32)
        negs.append(extract_features(a2, g2))

    # 2. Haptic buzz (single, double, continuous) with small/medium gyro
    for _ in range(180):
        a = rng.normal(0, 0.12, (WIN, 3)).astype(np.float32)
        g = rng.normal(0, float(rng.uniform(0.02, 0.25)), (WIN, 3)).astype(np.float32)
        amp = float(rng.uniform(1.8, 5.5))
        freq = float(rng.uniform(1.2, 3.0))
        axis = int(rng.integers(0, 3))
        if rng.random() < 0.5:
            s1, l1 = int(rng.integers(6, 20)), int(rng.integers(5, 16))
            s2, l2 = s1 + l1 + int(rng.integers(5, 16)), int(rng.integers(5, 16))
            a[s1:min(WIN, s1 + l1), axis] += amp * np.sin(t[s1:min(WIN, s1 + l1)] * freq)
            if s2 < WIN:
                a[s2:min(WIN, s2 + l2), axis] += amp * float(rng.uniform(0.7, 1.1)) * np.sin(t[s2:min(WIN, s2 + l2)] * freq)
        else:
            s0 = int(rng.integers(0, 15))
            e0 = min(WIN, s0 + int(rng.integers(25, 55)))
            a[s0:e0, axis] += amp * np.sin(t[s0:e0] * freq)
        negs.append(extract_features(a, g))

    # 3. Single sharp noise spike / random table knock (NOT a real double pinch)
    for _ in range(160):
        a = rng.normal(0, float(rng.uniform(0.15, 0.45)), (WIN, 3)).astype(np.float32)
        g = rng.normal(0, float(rng.uniform(0.05, 0.35)), (WIN, 3)).astype(np.float32)
        idx = int(rng.integers(8, 45))
        a[idx] += rng.normal(0, 1.5, 3).astype(np.float32)
        negs.append(extract_features(a, g))

    return np.asarray(negs, dtype=np.float32)


def build_dataset(sessions, augment_pos=True, add_synth_neg=True, rng=None):
    if rng is None:
        rng = np.random.default_rng(42)
    X_pos, meta_pos = [], []
    X_neg, meta_neg = [], []
    raw_pos_windows = []

    for sid, label, t, a, g, _gr in sessions:
        am = np.linalg.norm(a, axis=1)
        if label == "pinch":
            pairs = find_pinch_centers(t, a, g)
            print(f"  [pinch] session={sid}: found {len(pairs)} clean double-pinch pairs")
            pos_ranges = []
            for ev_id, (i1, i2, s0) in enumerate(pairs):
                pos_ranges.append((max(0, s0 - 20), min(len(am), s0 + WIN + 20)))
                if s0 + WIN <= len(am):
                    raw_pos_windows.append((a[s0:s0 + WIN].copy(), g[s0:s0 + WIN].copy()))
                shifts = [-4, -2, 0, 2, 4] if augment_pos else [0]
                for sh in shifts:
                    s = s0 + sh
                    if 0 <= s and s + WIN <= len(am):
                        seg_a = a[s:s + WIN]
                        seg_g = g[s:s + WIN]
                        X_pos.append(extract_features(seg_a, seg_g))
                        meta_pos.append((sid, ev_id, float(t[s])))
                        if augment_pos:
                            scale = float(rng.uniform(0.80, 1.30))
                            Q, _ = np.linalg.qr(rng.normal(size=(3, 3)))
                            if np.linalg.det(Q) < 0:
                                Q[:, 0] *= -1
                            na = (seg_a * scale + rng.normal(0, 0.05, seg_a.shape).astype(np.float32)) @ Q.astype(np.float32)
                            ng = (seg_g * float(rng.uniform(0.85, 1.25)) + rng.normal(0, 0.02, seg_g.shape).astype(np.float32)) @ Q.astype(np.float32)
                            X_pos.append(extract_features(na, ng))
                            meta_pos.append((sid, ev_id, float(t[s])))
            for s in range(0, len(am) - WIN + 1, 6):
                inside = any(not (s + WIN <= lo or s >= hi) for lo, hi in pos_ranges)
                if inside:
                    continue
                if float(am[s:s + WIN].max()) >= MIN_PEAK_TRIGGER:
                    X_neg.append(extract_features(a[s:s + WIN], g[s:s + WIN]))
                    meta_neg.append((sid, label, float(t[s])))
        else:
            cnt = 0
            for s in range(0, len(am) - WIN + 1, 3):
                if float(am[s:s + WIN].max()) >= MIN_PEAK_TRIGGER:
                    X_neg.append(extract_features(a[s:s + WIN], g[s:s + WIN]))
                    meta_neg.append((sid, label, float(t[s])))
                    cnt += 1
            print(f"  [{label}] session={sid}: {cnt} hard negative windows (max|a|>={MIN_PEAK_TRIGGER})")

    if add_synth_neg and raw_pos_windows:
        syn = build_synthetic_hard_negatives(rng, raw_pos_windows)
        for row in syn:
            X_neg.append(row)
            meta_neg.append(("synth", "synth_neg", 0.0))
        print(f"  [synth_neg]: added {len(syn)} synthetic hard negatives (single pinch, haptic, rest bumps)")

    return (
        np.asarray(X_pos, dtype=np.float32), meta_pos,
        np.asarray(X_neg, dtype=np.float32), meta_neg,
    )


def relu(x):
    return np.maximum(0.0, x)


def sigmoid(x):
    x = np.clip(x, -30.0, 30.0)
    return 1.0 / (1.0 + np.exp(-x))


def train_mlp(X_tr, y_tr, hidden=16, epochs=1200, lr=0.015, wd=0.015, seed=7):
    rng = np.random.default_rng(seed)
    mu = X_tr.mean(axis=0)
    sd = X_tr.std(axis=0) + 1e-4
    Xn = (X_tr - mu) / sd

    n, d = Xn.shape
    W1 = rng.normal(0, math.sqrt(2.0 / d), (d, hidden)).astype(np.float32)
    b1 = np.zeros(hidden, dtype=np.float32)
    W2 = rng.normal(0, math.sqrt(2.0 / hidden), (hidden, 1)).astype(np.float32)
    b2 = np.zeros(1, dtype=np.float32)

    # Class balancing weights
    n_pos = float((y_tr == 1).sum())
    n_neg = float((y_tr == 0).sum())
    w_pos = max(1.0, n_neg / max(1.0, n_pos)) * 0.85  # slight bias against FPs
    sw = np.where(y_tr == 1, w_pos, 1.0).astype(np.float32)[:, None]

    # Adam state
    params = [W1, b1, W2, b2]
    m = [np.zeros_like(p) for p in params]
    v = [np.zeros_like(p) for p in params]
    beta1, beta2, eps = 0.9, 0.999, 1e-8

    y = y_tr.astype(np.float32)[:, None]
    for ep in range(1, epochs + 1):
        z1 = Xn @ W1 + b1
        h1 = relu(z1)
        logits = h1 @ W2 + b2
        p = sigmoid(logits)
        err = (p - y) * sw / n

        dW2 = h1.T @ err + wd * W2
        db2 = err.sum(axis=0)
        dh1 = err @ W2.T
        dz1 = dh1 * (z1 > 0).astype(np.float32)
        dW1 = Xn.T @ dz1 + wd * W1
        db1 = dz1.sum(axis=0)

        step_lr = lr * (0.2 + 0.8 * 0.5 * (1.0 + math.cos(math.pi * ep / epochs)))
        grads = [dW1, db1, dW2, db2]
        for idx in range(4):
            m[idx] = beta1 * m[idx] + (1.0 - beta1) * grads[idx]
            v[idx] = beta2 * v[idx] + (1.0 - beta2) * (grads[idx] ** 2)
            mhat = m[idx] / (1.0 - beta1 ** ep)
            vhat = v[idx] / (1.0 - beta2 ** ep)
            params[idx] -= step_lr * mhat / (np.sqrt(vhat) + eps)

    return mu, sd, W1, b1, W2, b2


def predict_mlp(model, X):
    mu, sd, W1, b1, W2, b2 = model
    Xn = (X - mu) / sd
    h1 = relu(Xn @ W1 + b1)
    return sigmoid(h1 @ W2 + b2).ravel()


def eval_stream(model, session, threshold=0.80, cooldown_ms=1100.0, consec=2):
    sid, label, t, a, g, _gr = session
    am = np.linalg.norm(a, axis=1)
    hits = []
    last_hit = -1e9
    max_prob = 0.0
    streak = 0
    for s in range(0, len(am) - WIN + 1, 3):
        if float(am[s:s + WIN].max()) < MIN_PEAK_TRIGGER:
            streak = 0
            continue
        feat = extract_features(a[s:s + WIN], g[s:s + WIN])
        if not passes_physical_gate(feat):
            streak = 0
            continue
        p = float(predict_mlp(model, feat[None, :])[0])
        if p > max_prob:
            max_prob = p
        cur_t = float(t[s + WIN - 1])
        if p >= threshold:
            streak += 1
        else:
            streak = 0
        if streak >= consec and (cur_t - last_hit) >= cooldown_ms:
            hits.append((cur_t, p))
            last_hit = cur_t
            streak = 0
    return hits, max_prob


def export_kotlin(out_path: Path, model, threshold: float, n_features: int, hidden: int):
    mu, sd, W1, b1, W2, b2 = model

    def fmt_arr(arr):
        return ", ".join(f"{float(v):.6f}f" for v in arr.ravel())

    def fmt_mat(mat):
        rows = ["    floatArrayOf(" + fmt_arr(row) + ")" for row in mat]
        return "arrayOf(\n" + ",\n".join(rows) + "\n  )"

    code = f"""package ru.sakura.mobile.wear

import kotlin.math.abs
import kotlin.math.exp
import kotlin.math.max
import kotlin.math.min
import kotlin.math.sqrt

/**
 * Auto-generated by scripts/watch/train_pinch_ml.py
 * Tiny 100% rotation-invariant 2-layer MLP ({n_features} -> {hidden} -> 1)
 * Zero external dependencies, zero allocations per inference frame.
 */
object PinchMlModel {{
  const val WINDOW_SIZE = {WIN}
  const val MIN_PEAK_TRIGGER = {MIN_PEAK_TRIGGER:.2f}f
  const val DEFAULT_THRESHOLD = {threshold:.3f}f
  private const val NUM_FEATURES = {n_features}
  private const val HIDDEN = {hidden}

  private val MEAN = floatArrayOf({fmt_arr(mu)})
  private val STD = floatArrayOf({fmt_arr(sd)})
  private val W1: Array<FloatArray> = {fmt_mat(W1)}
  private val B1 = floatArrayOf({fmt_arr(b1)})
  private val W2 = floatArrayOf({fmt_arr(W2)})
  private val B2 = {float(b2[0]):.6f}f

  class Workspace {{
    val am = FloatArray(WINDOW_SIZE)
    val gm = FloatArray(WINDOW_SIZE)
    val jerk = FloatArray(WINDOW_SIZE)
    val feat = FloatArray(NUM_FEATURES)
    val h = FloatArray(HIDDEN)
  }}

  fun predict(
    ax: FloatArray, ay: FloatArray, az: FloatArray,
    gx: FloatArray, gy: FloatArray, gz: FloatArray,
    head: Int,
    ws: Workspace
  ): Float {{
    val am = ws.am
    val gm = ws.gm
    val jerk = ws.jerk
    var maxA = 0f
    var sumA = 0f
    var maxG = 0f
    var sumG = 0f
    var maxJ = 0f
    var sumJ = 0f
    var prevAx = 0f
    var prevAy = 0f
    var prevAz = 0f

    for (i in 0 until WINDOW_SIZE) {{
      var idx = head + i
      if (idx >= WINDOW_SIZE) idx -= WINDOW_SIZE
      val x = ax[idx]; val y = ay[idx]; val z = az[idx]
      val rx = gx[idx]; val ry = gy[idx]; val rz = gz[idx]
      val aMag = sqrt(x * x + y * y + z * z)
      val gMag = sqrt(rx * rx + ry * ry + rz * rz)
      am[i] = aMag
      gm[i] = gMag
      if (aMag > maxA) maxA = aMag
      sumA += aMag
      if (gMag > maxG) maxG = gMag
      sumG += gMag
      if (i == 0) {{
        jerk[0] = 0f
      }} else {{
        val dx = x - prevAx; val dy = y - prevAy; val dz = z - prevAz
        val j = sqrt(dx * dx + dy * dy + dz * dz)
        jerk[i] = j
        if (j > maxJ) maxJ = j
        sumJ += j
      }}
      prevAx = x; prevAy = y; prevAz = z
    }}

    if (maxA < MIN_PEAK_TRIGGER) return 0f

    val meanA = sumA / WINDOW_SIZE
    val meanG = sumG / WINDOW_SIZE
    val meanJ = sumJ / WINDOW_SIZE
    var varA = 0f
    var varG = 0f
    var cntHigh = 0
    var cntRel = 0
    val relThr = 0.45f * maxA
    for (i in 0 until WINDOW_SIZE) {{
      val da = am[i] - meanA; varA += da * da
      val dg = gm[i] - meanG; varG += dg * dg
      if (am[i] >= 1.5f) cntHigh++
      if (am[i] >= relThr) cntRel++
    }}
    val stdA = sqrt(varA / WINDOW_SIZE)
    val stdG = sqrt(varG / WINDOW_SIZE)

    val feat = ws.feat
    val invMaxA = 1f / (maxA + 1e-4f)
    for (b in 0 until 8) {{
      val s = b * 8
      var bm = 0f
      for (k in 0 until 8) if (am[s + k] > bm) bm = am[s + k]
      feat[b] = bm * invMaxA
    }}

    var p1i = 6
    var p1v = -1f
    for (i in 6..26) {{
      if (am[i] > p1v) {{ p1v = am[i]; p1i = i }}
    }}
    val p2Start = min(50, p1i + 12)
    var p2i = p2Start
    var p2v = -1f
    for (i in p2Start..52) {{
      if (am[i] > p2v) {{ p2v = am[i]; p2i = i }}
    }}

    val p1Sharp = p1v / (localMean(am, p1i, 4) + 0.1f)
    val p2Sharp = p2v / (localMean(am, p2i, 4) + 0.1f)

    val tLo = min(WINDOW_SIZE - 1, p1i + 4)
    val tHi = max(tLo + 1, p2i - 3)
    var trough = am[tLo]
    var midSumA = 0f
    var midSumG = 0f
    for (i in tLo until tHi) {{
      if (am[i] < trough) trough = am[i]
      midSumA += am[i]
      midSumG += gm[i]
    }}
    val midLen = (tHi - tLo).toFloat()
    val midMeanA = midSumA / midLen
    val midMeanG = midSumG / midLen

    val preHi = max(4, p1i - 5)
    var preSumA = 0f
    var preMaxG = 0f
    for (i in 0 until preHi) {{
      preSumA += am[i]
      if (gm[i] > preMaxG) preMaxG = gm[i]
    }}
    val preA = preSumA / preHi

    var postSumA = 0f
    for (i in 56 until WINDOW_SIZE) postSumA += am[i]
    val postA = postSumA / (WINDOW_SIZE - 56)

    var p1Idx = head + p1i; if (p1Idx >= WINDOW_SIZE) p1Idx -= WINDOW_SIZE
    var p2Idx = head + p2i; if (p2Idx >= WINDOW_SIZE) p2Idx -= WINDOW_SIZE
    val p1Dot = ax[p1Idx] * ax[p2Idx] + ay[p1Idx] * ay[p2Idx] + az[p1Idx] * az[p2Idx]
    val cosSigned = p1Dot / (p1v * p2v + 1e-4f)
    val cosAbs = abs(cosSigned)

    val p1G = localMean(gm, p1i, 2)
    val p2G = localMean(gm, p2i, 2)

    val pMin = min(p1v, p2v)
    val pMax = max(p1v, p2v)
    val rLo = min(WINDOW_SIZE - 2, p2i + 10)
    val rHi = min(WINDOW_SIZE, p2i + 22)
    var rebV = 0f
    for (i in rLo until rHi) if (am[i] > rebV) rebV = am[i]

    val pRatio = pMin / (pMax + 0.1f)
    val troughR = trough / (pMin + 0.1f)
    val gapSamples = p2i - p1i
    val dutyRel = cntRel / 64f
    // Hard physical pre-gate: rejects rest tremor, single impulses, haptic buzz, and big wrist waves.
    if (p1v < 1.90f || p2v < 1.45f || pRatio < 0.35f || troughR > 0.45f ||
        gapSamples !in 12..36 || p1G < 0.16f || p2G < 0.18f || maxG > 3.50f ||
        dutyRel > 0.42f || p1Sharp < 1.10f || p2Sharp < 1.05f || preA > 1.60f) {{
      return 0f
    }}

    feat[8] = min(maxA, 15f) / 10f
    feat[9] = min(meanA, 8f) / 4f
    feat[10] = min(stdA, 6f) / 3f
    feat[11] = min(maxG, 12f) / 6f
    feat[12] = min(meanG, 8f) / 4f
    feat[13] = min(stdG, 5f) / 2.5f
    feat[14] = min(maxA / (maxG + 0.2f), 20f) / 10f
    feat[15] = min(meanA / (meanG + 0.1f), 15f) / 8f
    feat[16] = min(maxJ / (meanA + 0.2f), 15f) / 8f
    feat[17] = min(p1v, 12f) / 6f
    feat[18] = min(p2v, 12f) / 6f
    feat[19] = pMin / (pMax + 0.1f)
    feat[20] = trough / (pMin + 0.1f)
    feat[21] = (p2i - p1i) / 64f
    feat[22] = p1Sharp / 3f
    feat[23] = p2Sharp / 3f
    feat[24] = min(preA, 5f) / 2.5f
    feat[25] = min(preMaxG, 6f) / 3f
    feat[26] = min(midMeanA, 6f) / 3f
    feat[27] = min(midMeanG, 6f) / 3f
    feat[28] = min(postA, 5f) / 2.5f
    feat[29] = cosAbs
    feat[30] = cosSigned
    feat[31] = min(p1G, 6f) / 3f
    feat[32] = min(p2G, 6f) / 3f
    feat[33] = cntHigh / 64f
    feat[34] = cntRel / 64f
    feat[35] = min(rebV / (pMin + 0.1f), 2f)
    feat[36] = min(meanJ, 5f) / 2.5f

    val h = ws.h
    for (j in 0 until HIDDEN) {{
      var acc = B1[j]
      for (i in 0 until NUM_FEATURES) {{
        acc += ((feat[i] - MEAN[i]) / STD[i]) * W1[i][j]
      }}
      h[j] = if (acc > 0f) acc else 0f
    }}
    var logit = B2
    for (j in 0 until HIDDEN) logit += h[j] * W2[j]
    val clamped = max(-30f, min(30f, logit))
    return 1f / (1f + exp(-clamped))
  }}

  private fun localMean(arr: FloatArray, c: Int, r: Int): Float {{
    val lo = max(0, c - r)
    val hi = min(WINDOW_SIZE, c + r + 1)
    var s = 0f
    for (i in lo until hi) s += arr[i]
    return s / (hi - lo)
  }}
}}
"""
    out_path.write_text(code, encoding="utf-8")
    print(f"Exported {out_path} ({len(code.encode('utf-8'))} bytes)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", required=True, type=Path)
    ap.add_argument("--out-kt", type=Path, default=None)
    ap.add_argument("--hidden", type=int, default=16)
    ap.add_argument("--threshold", type=float, default=0.80)
    args = ap.parse_args()

    sessions = load_sessions(args.csv)
    print(f"Loaded {len(sessions)} sessions:")
    pinch_sessions = [s for s in sessions if s[1] == "pinch"]
    neg_sessions = [s for s in sessions if s[1] != "pinch"]

    # 1. Strict Leave-One-Pinch-Session-Out + 2-fold chronological split on typing & idle
    print("\n=== CROSS-SESSION VALIDATION (pose-generalization + 2-fold neg) ===")
    for hold_idx in range(len(pinch_sessions)):
        val_p = pinch_sessions[hold_idx]
        tr_p = [s for i, s in enumerate(pinch_sessions) if i != hold_idx]
        for fold in (0, 1):
            tr_neg, val_neg = [], []
            for sid, lbl, t, a, g, gr in neg_sessions:
                mid = len(t) // 2
                h1 = (sid + "_h1", lbl, t[:mid], a[:mid], g[:mid], gr[:mid])
                h2 = (sid + "_h2", lbl, t[mid:] - t[mid], a[mid:], g[mid:], gr[mid:])
                tr_neg.append(h1 if fold == 0 else h2)
                val_neg.append(h2 if fold == 0 else h1)
            Xp, _, Xn, _ = build_dataset(tr_p + tr_neg, augment_pos=True)
            X = np.vstack([Xp, Xn])
            y = np.concatenate([np.ones(len(Xp)), np.zeros(len(Xn))])
            model = train_mlp(X, y, hidden=args.hidden, epochs=900, wd=0.04)
            expected_pairs = find_pinch_centers(val_p[2], val_p[3], val_p[4])
            hits_p, _ = eval_stream(model, val_p, threshold=args.threshold, cooldown_ms=950.0, consec=2)
            tp = sum(1 for _, _, s0 in expected_pairs if any(val_p[2][s0] <= ht <= val_p[2][min(len(val_p[2]) - 1, s0 + WIN + 25)] for ht, _ in hits_p))
            neg_str = []
            for vn in val_neg:
                hn, mp = eval_stream(model, vn, threshold=args.threshold, cooldown_ms=950.0, consec=2)
                neg_str.append(f"{vn[1]}_FP={len(hn)}(max={mp:.2f})")
            print(f"  Val={val_p[0]} fold={fold}: pinch_TP={tp}/{len(expected_pairs)} raw_hits={len(hits_p)} | " + " ".join(neg_str))

    # 2. Final production model trained on ALL sessions (with strong 3D rotation augmentation)
    print("\n=== TRAINING FINAL MODEL ON ALL DATA ===")
    Xp, _, Xn, _ = build_dataset(sessions, augment_pos=True)
    X = np.vstack([Xp, Xn])
    y = np.concatenate([np.ones(len(Xp)), np.zeros(len(Xn))])
    print(f"Total train samples: pos={len(Xp)} neg={len(Xn)} features={X.shape[1]}")
    final_model = train_mlp(X, y, hidden=args.hidden, epochs=1200, wd=0.04)
    for thr in [0.65, 0.75, 0.80, 0.85, 0.90]:
        print(f"  thr={thr:.2f} (c=2): ", end="")
        for s in sessions:
            hits, mp = eval_stream(final_model, s, threshold=thr, cooldown_ms=950.0, consec=2)
            if s[1] == "pinch":
                exp = find_pinch_centers(s[2], s[3], s[4])
                tp = sum(1 for _, _, s0 in exp if any(s[2][s0] <= ht <= s[2][min(len(s[2]) - 1, s0 + WIN + 25)] for ht, _ in hits))
                print(f"pinch={tp}/{len(exp)}(raw={len(hits)}) ", end="")
            else:
                print(f"{s[1]}_FP={len(hits)}(max={mp:.2f}) ", end="")
        print()

    if args.out_kt:
        export_kotlin(args.out_kt, final_model, args.threshold, X.shape[1], args.hidden)

    # Print 1 reference pinch window prediction for Kotlin parity unit test
    p0 = pinch_sessions[0]
    pairs0 = find_pinch_centers(p0[2], p0[3], p0[4])
    if pairs0:
        s0 = pairs0[2][2]
        ref_prob = float(predict_mlp(final_model, extract_features(p0[3][s0:s0 + WIN], p0[4][s0:s0 + WIN])[None, :])[0])
        print(f"Reference window parity: session={p0[0]} s0={s0} prob={ref_prob:.6f}")


if __name__ == "__main__":
    main()
