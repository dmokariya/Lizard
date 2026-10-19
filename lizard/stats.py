"""Multiple-testing-robust performance statistics.

A strategy's raw Sharpe says almost nothing once you have tried many ideas: the
best of N random strategies looks impressive by construction. These helpers turn
a set of trial results into a *deflated* verdict — the probability the selected
strategy's Sharpe is real rather than the lucky maximum of a search.

Bailey & López de Prado, "The Deflated Sharpe Ratio" (2014). Pure stdlib math
(`statistics.NormalDist`) so there is no scipy dependency.
"""

from __future__ import annotations

import math
from statistics import NormalDist

_PHI = NormalDist()
_EULER_GAMMA = 0.5772156649015329


def _mean(values) -> float:
    return sum(values) / len(values) if values else 0.0


def _std(values, ddof: int = 1) -> float:
    n = len(values)
    if n <= ddof:
        return 0.0
    m = _mean(values)
    return math.sqrt(sum((v - m) ** 2 for v in values) / (n - ddof))


def moments(returns: list[float]) -> dict:
    """Mean, std, skew and (Pearson, normal=3) kurtosis of a return series."""
    n = len(returns)
    if n < 2:
        return {"n": n, "mean": 0.0, "std": 0.0, "skew": 0.0, "kurtosis": 3.0, "sharpe": 0.0}
    m = _mean(returns)
    sd = _std(returns)
    if sd <= 0:
        return {"n": n, "mean": m, "std": 0.0, "skew": 0.0, "kurtosis": 3.0, "sharpe": 0.0}
    z = [(v - m) / sd for v in returns]
    skew = sum(x ** 3 for x in z) / n
    kurt = sum(x ** 4 for x in z) / n
    return {"n": n, "mean": m, "std": sd, "skew": skew, "kurtosis": kurt, "sharpe": m / sd}


def sharpe(returns: list[float], periods_per_year: float | None = None) -> float:
    """Per-period Sharpe, optionally annualised (non-excess; rf assumed 0)."""
    m = moments(returns)
    sr = m["sharpe"]
    return sr * math.sqrt(periods_per_year) if periods_per_year else sr


def probabilistic_sharpe_ratio(sr: float, n: int, skew: float, kurt: float,
                               benchmark_sr: float = 0.0) -> float:
    """PSR: probability the true Sharpe exceeds `benchmark_sr`, given the sample
    length and the return distribution's skew/kurtosis (non-annualised basis)."""
    if n < 2 or not math.isfinite(sr):
        return 0.0
    var_term = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    denom = math.sqrt(max(var_term, 1e-12))
    z = (sr - benchmark_sr) * math.sqrt(n - 1) / denom
    return _PHI.cdf(z)


def expected_max_sharpe(sr_std: float, n_trials: int) -> float:
    """Expected maximum Sharpe of `n_trials` independent strategies whose Sharpe
    estimates have standard deviation `sr_std` (the search's selection bias)."""
    if n_trials <= 1 or sr_std <= 0:
        return 0.0
    a = _PHI.inv_cdf(1.0 - 1.0 / n_trials)
    b = _PHI.inv_cdf(1.0 - 1.0 / (n_trials * math.e))
    return sr_std * ((1.0 - _EULER_GAMMA) * a + _EULER_GAMMA * b)


def deflated_sharpe_ratio(returns: list[float], n_trials: int,
                          sr_variance: float) -> dict:
    """DSR for one strategy, benchmarked against the expected best-of-`n_trials`.

    Returns the deflated probability plus the inputs, so a report can show *why*
    a promising Sharpe was discounted."""
    m = moments(returns)
    sr0 = expected_max_sharpe(math.sqrt(max(sr_variance, 0.0)), n_trials)
    dsr = probabilistic_sharpe_ratio(m["sharpe"], m["n"], m["skew"], m["kurtosis"],
                                     benchmark_sr=sr0)
    return {
        "sharpe": round(m["sharpe"], 4),
        "psr": round(probabilistic_sharpe_ratio(m["sharpe"], m["n"], m["skew"], m["kurtosis"]), 4),
        "deflated_sharpe": round(dsr, 4),
        "expected_max_sharpe": round(sr0, 4),
        "n": m["n"],
        "skew": round(m["skew"], 3),
        "kurtosis": round(m["kurtosis"], 3),
        "n_trials": n_trials,
    }


def trial_sharpe_variance(sharpes: list[float]) -> float:
    """Variance of the per-trial Sharpe estimates, the DSR selection-bias input."""
    if len(sharpes) < 2:
        return 0.0
    return _std(sharpes) ** 2


def deflated_sharpe_from_moments(m: dict, n_trials: int, sr_std: float) -> dict:
    """Re-deflate an already-summarised Sharpe for a larger search.

    Walk-forward results store the moments (`sharpe`, `n`, `skew`, `kurtosis`)
    rather than the raw returns, so a gate can account for trials that happened
    outside the replay (parameter sweeps, windows, strategy selection).
    """
    sr = float(m.get("sharpe") or 0.0)
    n = int(m.get("n") or 0)
    sr0 = expected_max_sharpe(sr_std, n_trials)
    dsr = probabilistic_sharpe_ratio(sr, n, float(m.get("skew") or 0.0),
                                     float(m.get("kurtosis") or 3.0),
                                     benchmark_sr=sr0)
    return {"deflated_sharpe": round(dsr, 4),
            "expected_max_sharpe": round(sr0, 4),
            "n_trials": int(n_trials)}
