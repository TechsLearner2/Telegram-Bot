"""Tiny local ML: pure-Python logistic regression on bar features.

Walk-forward: train on the first 70% of bars, evaluate on the last 30%,
report P(next bar up) for the latest bar. Deliberately dependency-free —
Render free has 512 MB RAM and a scikit-learn import alone can OOM the
bot; this trains in milliseconds with ~0 extra memory. Analysis only.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

MIN_BARS = 60          # need enough for a 70/30 split with both classes
TRAIN_FRACTION = 0.70
_EPOCHS = 400
_LR = 0.5


@dataclass(frozen=True)
class MlResult:
    p_up: float            # P(next bar closes higher) for the latest bar
    accuracy: float        # holdout accuracy (0.0 when no usable holdout)
    holdout_n: int         # holdout samples (>= 10 makes accuracy meaningful)
    train_accuracy: float
    n: int                 # total labelled samples


def _ema_at(closes: list[float], i: int, period: int = 9) -> float:
    """EMA of closes ending at index i (seed = SMA of first `period` pts)."""
    start = max(0, i - (period - 1))
    window = closes[start : i + 1]
    if len(window) < 2:
        return window[0] if window else 0.0
    k = 2.0 / (period + 1)
    e = sum(window) / len(window)
    for v in window[1:]:
        e = v * k + e * (1.0 - k)
    return e


def _features(closes: list[float], volumes: list[float], i: int) -> list[float]:
    """Fixed-length feature vector using only data up to index i (no leakage)."""
    c = closes[i]
    ret1 = (c / closes[i - 1] - 1.0) if i >= 1 and closes[i - 1] else 0.0
    ret5 = (c / closes[i - 5] - 1.0) if i >= 5 and closes[i - 5] else 0.0
    lo = min(closes[max(0, i - 19) : i + 1])
    hi = max(closes[max(0, i - 19) : i + 1])
    range_pos = ((c - lo) / (hi - lo)) if hi > lo else 0.5
    e9 = _ema_at(closes, i, 9)
    ema_dist = ((c - e9) / c) if c else 0.0
    vol_slice = volumes[max(0, i - 19) : i + 1]
    avg_vol = sum(vol_slice) / len(vol_slice) if vol_slice else 0.0
    vol_ratio = (volumes[i] / avg_vol) if avg_vol > 0 else 1.0
    return [ret1, ret5, range_pos, ema_dist, vol_ratio]


def _sigmoid(z: float) -> float:
    if z < -500:
        return 0.0
    if z > 500:
        return 1.0
    return 1.0 / (1.0 + math.exp(-z))


def analyze(closes: list[float], volumes: list[float] | None = None) -> MlResult | None:
    """Train walk-forward on `closes`; None when data is too thin/degenerate."""
    n = len(closes)
    if n < MIN_BARS:
        return None
    if volumes is None or len(volumes) != n:
        volumes = [0.0] * n

    # features at i, label = next bar up (i in 0..n-2)
    X = [_features(closes, volumes, i) for i in range(n - 1)]
    y = [1 if closes[i + 1] > closes[i] else 0 for i in range(n - 1)]
    split = int(len(X) * TRAIN_FRACTION)
    x_train, y_train = X[:split], y[:split]
    x_test, y_test = X[split:], y[split:]
    if len(x_train) < 20 or len(set(y_train)) < 2:
        return None

    # standardize from TRAIN stats only
    d = len(x_train[0])
    means = [sum(row[j] for row in x_train) / len(x_train) for j in range(d)]
    stds = []
    for j in range(d):
        var = sum((row[j] - means[j]) ** 2 for row in x_train) / len(x_train)
        stds.append(math.sqrt(var) if var > 0 else 1.0)

    def prep(row: list[float]) -> list[float]:
        return [(row[j] - means[j]) / stds[j] for j in range(d)]

    x_train = [prep(r) for r in x_train]
    x_test = [prep(r) for r in x_test]

    w = [0.0] * d
    b = 0.0
    m = len(x_train)
    for _ in range(_EPOCHS):
        grad_w = [0.0] * d
        grad_b = 0.0
        for row, label in zip(x_train, y_train):
            err = _sigmoid(sum(w[j] * row[j] for j in range(d)) + b) - label
            for j in range(d):
                grad_w[j] += err * row[j]
            grad_b += err
        for j in range(d):
            w[j] -= _LR * grad_w[j] / m
        b -= _LR * grad_b / m

    def predict(row: list[float]) -> int:
        return 1 if _sigmoid(sum(w[j] * row[j] for j in range(d)) + b) >= 0.5 else 0

    train_hits = sum(predict(r) == lab for r, lab in zip(x_train, y_train))
    train_acc = train_hits / m
    if len(x_test) >= 10:
        test_hits = sum(predict(r) == lab for r, lab in zip(x_test, y_test))
        accuracy = test_hits / len(x_test)
        holdout_n = len(x_test)
    else:
        accuracy, holdout_n = 0.0, 0

    # latest bar features (bar n-1 — the one we predict next)
    latest = prep(_features(closes, volumes, n - 1))
    p_up = _sigmoid(sum(w[j] * latest[j] for j in range(d)) + b)

    return MlResult(
        p_up=p_up,
        accuracy=accuracy,
        holdout_n=holdout_n,
        train_accuracy=train_acc,
        n=len(X),
    )
