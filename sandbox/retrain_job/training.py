"""Training data generation and logistic regression fitting with numpy."""

import json
from pathlib import Path

import numpy as np

from sandbox.common.keys import MODEL_FEATURES_LIST

# ============= Constants =============

TRUE_WEIGHTS = np.array([0.8, -0.5, 0.3, 0.0, 0.6, -0.4, 0.2, 0.1])
LEARNING_RATE = 0.5
EPOCHS = 300


def generate_batch(n_rows: int, seed: int) -> list[dict]:
    """
    Generate a valid training batch from the reference distribution.

    Parameters
    ----------
    n_rows : int
        Number of rows.
    seed : int
        Generator seed.

    Returns
    -------
    rows_list : list[dict]
        Rows with the 8 features and a 0/1 label.
    """
    rng = np.random.default_rng(seed)
    features = rng.normal(0.0, 1.0, size=(n_rows, len(MODEL_FEATURES_LIST)))
    probabilities = 1 / (1 + np.exp(-(features @ TRUE_WEIGHTS)))
    labels = (rng.uniform(size=n_rows) < probabilities).astype(int)
    return [
        {**dict(zip(MODEL_FEATURES_LIST, map(float, row), strict=True)), "label": int(label)}
        for row, label in zip(features, labels, strict=True)
    ]


def write_batch(path: Path, rows_list: list[dict]) -> None:
    """One-line helper writing rows as JSON lines."""
    path.write_text("".join(json.dumps(row) + "\n" for row in rows_list))


def fit_logistic(rows_list: list[list[float]]) -> tuple[np.ndarray, float, float]:
    """
    Fit logistic regression by full-batch gradient descent.

    Parameters
    ----------
    rows_list : list[list[float]]
        Each row is 8 features followed by the label.

    Returns
    -------
    weights : np.ndarray
        Coefficients, shape (8,).
    bias : float
        Intercept.
    train_log_loss : float
        Final mean log loss on the batch.
    """
    data = np.asarray(rows_list, dtype=np.float64)
    features, labels = data[:, :-1], data[:, -1]
    weights = np.zeros(features.shape[1])
    bias = 0.0
    for _ in range(EPOCHS):
        probabilities = 1 / (1 + np.exp(-(features @ weights + bias)))
        gradient = probabilities - labels
        weights -= LEARNING_RATE * features.T @ gradient / len(labels)
        bias -= LEARNING_RATE * float(gradient.mean())
    probabilities = np.clip(1 / (1 + np.exp(-(features @ weights + bias))), 1e-9, 1 - 1e-9)
    log_loss = float(
        -np.mean(labels * np.log(probabilities) + (1 - labels) * np.log(1 - probabilities))
    )
    return weights, bias, log_loss
