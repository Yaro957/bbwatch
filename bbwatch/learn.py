"""Pure-stdlib logistic regression helper for tuning weights from feedback labels."""

from __future__ import annotations

import math
from dataclasses import dataclass

MIN_TRAINING_SAMPLES = 50


@dataclass(frozen=True, slots=True)
class ModelComparison:
    """Comparison between learned logistic regression and the current heuristic."""

    samples: int
    train_size: int
    test_size: int
    heuristic_log_loss: float
    model_log_loss: float
    learned_weights: tuple[float, ...]
    bias: float
    beats_heuristic: bool


def _sigmoid(z: float) -> float:
    if z >= 0:
        exp_neg = math.exp(-z)
        return 1.0 / (1.0 + exp_neg)
    exp_pos = math.exp(z)
    return exp_pos / (1.0 + exp_pos)


def _log_loss(preds: list[float], labels: list[float]) -> float:
    eps = 1e-12
    total = 0.0
    for p, y in zip(preds, labels, strict=True):
        clipped = min(1.0 - eps, max(eps, p))
        total += -(y * math.log(clipped) + (1.0 - y) * math.log(1.0 - clipped))
    return total / max(1, len(labels))


def fit_and_compare(
    rows: list[tuple[str, float, float, float]],
    *,
    min_samples: int = MIN_TRAINING_SAMPLES,
    epochs: int = 400,
    lr: float = 0.5,
    l2: float = 0.01,
) -> ModelComparison | None:
    """Evaluate a 2-feature logistic model on stored `(verdict, quality, opportunity, score)`.

    Returns None when fewer than `min_samples` binary labels (`found` vs `ignored`) exist.
    """
    features: list[tuple[float, float]] = []
    labels: list[float] = []
    heuristic_preds: list[float] = []

    for verdict, quality, opportunity, score in rows:
        v = verdict.strip().lower()
        if v == "found":
            y = 1.0
        elif v == "ignored":
            y = 0.0
        else:
            continue
        features.append((quality / 100.0, opportunity))
        labels.append(y)
        heuristic_preds.append(max(0.01, min(0.99, score / 100.0)))

    n = len(labels)
    if n < min_samples:
        return None

    split = max(1, int(n * 0.8))
    x_train, y_train = features[:split], labels[:split]
    x_test, y_test = features[split:], labels[split:]
    h_test = heuristic_preds[split:]

    w0, w1, b = 0.0, 0.0, 0.0
    m = float(len(y_train))
    for _ in range(epochs):
        g0 = g1 = gb = 0.0
        for (x0, x1), y in zip(x_train, y_train, strict=True):
            p = _sigmoid(w0 * x0 + w1 * x1 + b)
            diff = p - y
            g0 += diff * x0
            g1 += diff * x1
            gb += diff
        w0 -= lr * (g0 / m + l2 * w0)
        w1 -= lr * (g1 / m + l2 * w1)
        b -= lr * (gb / m)

    m_test = [_sigmoid(w0 * x0 + w1 * x1 + b) for x0, x1 in x_test]
    h_loss = _log_loss(h_test, y_test)
    m_loss = _log_loss(m_test, y_test)

    return ModelComparison(
        samples=n,
        train_size=len(y_train),
        test_size=len(y_test),
        heuristic_log_loss=round(h_loss, 4),
        model_log_loss=round(m_loss, 4),
        learned_weights=(round(w0, 4), round(w1, 4)),
        bias=round(b, 4),
        beats_heuristic=m_loss < h_loss,
    )
