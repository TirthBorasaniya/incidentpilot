"""Population stability index between binned distributions, with a standard-normal
reference binned at its deciles."""

import numpy as np

# ============= Constants =============

# deciles of the standard normal distribution, the reference used for request features
STANDARD_NORMAL_DECILES = np.array(
    [
        -1.2815516,
        -0.8416212,
        -0.5244005,
        -0.2533471,
        0.0,
        0.2533471,
        0.5244005,
        0.8416212,
        1.2815516,
    ]
)
REFERENCE_PROPORTIONS = np.full(10, 0.1)


def compute_psi(
    reference_counts: np.ndarray, current_counts: np.ndarray, eps: float = 1e-6
) -> float:
    """
    Compute the population stability index between two binned distributions.

    Parameters
    ----------
    reference_counts : np.ndarray
        Bin counts or proportions of the reference window, shape (n_bins,).
    current_counts : np.ndarray
        Bin counts of the current window, shape (n_bins,).
    eps : float
        Floor applied to bin proportions to avoid division by zero.

    Returns
    -------
    psi : float
        Population stability index, non-negative.
    """
    reference = np.maximum(np.asarray(reference_counts, dtype=float), 0)
    current = np.maximum(np.asarray(current_counts, dtype=float), 0)
    if reference.sum() == 0 or current.sum() == 0:
        return 0.0
    reference_share = np.maximum(reference / reference.sum(), eps)
    current_share = np.maximum(current / current.sum(), eps)
    return float(
        np.sum((current_share - reference_share) * np.log(current_share / reference_share))
    )


def psi_against_standard_normal(values: np.ndarray) -> float:
    """
    PSI of a sample against the standard normal, using the normal's deciles as bin edges.

    Parameters
    ----------
    values : np.ndarray
        Observed values, shape (n,).

    Returns
    -------
    psi : float
        PSI; 0.0 for an empty sample.
    """
    if len(values) == 0:
        return 0.0
    bin_indices = np.searchsorted(STANDARD_NORMAL_DECILES, values, side="right")
    current_counts = np.bincount(bin_indices, minlength=10)
    return compute_psi(REFERENCE_PROPORTIONS, current_counts)
