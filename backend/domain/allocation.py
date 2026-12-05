"""Bayesian tray allocation from the candidate mold's trial readings.

Each gram band keeps an independent Beta(1, 1) prior on its stick rate and is
updated with the candidate arm's stuck/clean counts from this press trial:

    p_stick_b | readings ~ Beta(1 + stuck_b, 1 + clean_b)

A future piece's clean count is therefore Beta-Binomial posterior predictive;
the uncertainty of the not-yet-measured stick rate is integrated instead of
replaced by a point estimate.  The total number of clean cakes on a filled
tray is the convolution of the bands' predictive distributions.

Two maximisation metrics drive the tray plan:

* ``confidence`` -- P(total clean pieces >= required_clean);
* ``expected_sticky_groups`` -- expected number of gram bands that produce at
  least one stuck piece among the pieces allocated to them (the mentor wants
  apprentices to see more sticking groups).

A plan is pruned when another plan is strictly better on BOTH metrics
(Pareto domination).  A plan below the mentor's confidence floor must not be
turned into a requisition.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.stats import betabinom

PRIOR_STRENGTH = 1.0
EPS = 1e-12


@dataclass(frozen=True)
class BandReading:
    """Candidate-mold readings for one enrolled gram band."""

    band: str
    total: int
    stuck: int

    @property
    def clean(self) -> int:
        return self.total - self.stuck

    @property
    def stick_posterior(self) -> tuple[float, float]:
        """Beta parameters of the stick-rate posterior."""
        return PRIOR_STRENGTH + self.stuck, PRIOR_STRENGTH + self.clean

    @property
    def clean_posterior(self) -> tuple[float, float]:
        """Beta parameters of the clean-rate posterior."""
        return PRIOR_STRENGTH + self.clean, PRIOR_STRENGTH + self.stuck

    @property
    def posterior_mean_stick_rate(self) -> float:
        a, b = self.stick_posterior
        return a / (a + b)

    @property
    def posterior_stick_ci95(self) -> tuple[float, float]:
        from scipy.stats import beta

        a, b = self.stick_posterior
        lo, hi = beta.ppf([0.025, 0.975], a, b)
        return float(lo), float(hi)


def clean_count_pmf(pieces: int, reading: BandReading) -> np.ndarray:
    """PMF of the number of clean pieces among ``pieces`` future pieces.

    Marginal over the clean-rate posterior (Beta-Binomial).  Index k is the
    number of clean pieces, k in 0..pieces.
    """
    if pieces < 0:
        raise ValueError("pieces must be non-negative")
    a_clean, b_stick = reading.clean_posterior
    ks = np.arange(pieces + 1, dtype=float)
    pmf = betabinom.pmf(ks, pieces, a_clean, b_stick)
    pmf = np.clip(pmf, 0.0, 1.0)
    total = float(pmf.sum())
    if total > 0:
        pmf /= total
    return pmf


def zero_stick_probability(pieces: int, reading: BandReading) -> float:
    """P(every one of ``pieces`` pieces releases cleanly in this band)."""
    if pieces == 0:
        return 1.0
    a_stick, b_clean = reading.stick_posterior
    return float(betabinom.pmf(0, pieces, a_stick, b_clean))


def convolve_clean_distributions(pmfs: list[np.ndarray]) -> np.ndarray:
    """Exact distribution of the sum of independent clean counts."""
    if not pmfs:
        return np.array([1.0])
    dist = np.array([1.0], dtype=float)
    for pmf in pmfs:
        dist = np.convolve(dist, pmf)
    dist /= dist.sum()
    return dist


def evaluate_plan(
    counts: dict[str, int],
    readings: dict[str, BandReading],
    required_clean: int,
    band_order: list[str] | None = None,
) -> dict:
    """Score one allocation ``{band: pieces_taken}``.

    Returns JSON-serialisable metrics plus per-band detail.  The allocation
    total is the number of tray positions filled.
    """
    order = band_order or list(counts)
    missing = [b for b in order if b not in readings]
    if missing:
        raise KeyError(f"no candidate readings for bands: {missing}")
    if required_clean < 1:
        raise ValueError("required_clean must be positive")

    per_band: list[dict] = []
    pmfs: list[np.ndarray] = []
    total_pieces = 0
    confidence = 0.0
    expected_sticky_groups = 0.0
    expected_stuck_pieces = 0.0

    for band in order:
        pieces = int(counts.get(band, 0))
        if pieces < 0:
            raise ValueError(f"negative piece count for band {band}")
        reading = readings[band]
        total_pieces += pieces
        pmf = clean_count_pmf(pieces, reading) if pieces else np.array([1.0])
        pmfs.append(pmf)
        all_clean = zero_stick_probability(pieces, reading)
        sticky_probability = 1.0 - all_clean if pieces > 0 else 0.0
        expected_sticky_groups += sticky_probability
        expected_stuck_pieces += pieces * reading.posterior_mean_stick_rate
        lo, hi = reading.posterior_stick_ci95
        per_band.append(
            {
                "band": band,
                "pieces": pieces,
                "observed_total": reading.total,
                "observed_stuck": reading.stuck,
                "observed_clean": reading.clean,
                "posterior_stick_mean": reading.posterior_mean_stick_rate,
                "posterior_stick_ci95": [lo, hi],
                "probability_band_sticks": float(sticky_probability),
                "probability_all_clean": float(all_clean),
                "expected_stuck_pieces": float(pieces * reading.posterior_mean_stick_rate),
            }
        )

    distribution = convolve_clean_distributions(pmfs)
    if required_clean <= total_pieces:
        confidence = float(distribution[required_clean:].sum())
    else:
        confidence = 0.0
    confidence = min(1.0, max(0.0, confidence))

    return {
        "lines": [{"band": b, "pieces": int(counts.get(b, 0))} for b in order],
        "total_pieces": total_pieces,
        "required_clean": required_clean,
        "confidence": confidence,
        "shortfall_probability": 1.0 - confidence,
        "expected_sticky_groups": float(expected_sticky_groups),
        "expected_stuck_pieces": float(expected_stuck_pieces),
        "per_band": per_band,
    }


def enumerate_plans(
    bands: list[str],
    stock: dict[str, int],
    tray_positions: int,
) -> list[dict[str, int]]:
    """All integer allocations filling exactly ``tray_positions`` slots.

    Each band contributes between 0 and its remaining same-seal stock.  Bands
    are enumerated in ``bands`` order; returned dicts include every band.
    """
    if tray_positions < 0:
        raise ValueError("tray_positions must be non-negative")
    caps = [max(0, int(stock.get(b, 0))) for b in bands]
    plans: list[dict[str, int]] = []
    counts: list[int] = []

    def recurse(index: int, remaining: int) -> None:
        if index == len(bands) - 1:
            if 0 <= remaining <= caps[index]:
                counts.append(remaining)
                plans.append({b: counts[i] for i, b in enumerate(bands)})
                counts.pop()
            return
        cap = min(caps[index], remaining)
        for take in range(cap + 1):
            counts.append(take)
            recurse(index + 1, remaining - take)
            counts.pop()

    if bands:
        recurse(0, tray_positions)
    elif tray_positions == 0:
        plans.append({})
    return plans


def plan_candidates(
    readings: dict[str, BandReading],
    stock: dict[str, int],
    tray_positions: int,
    required_clean: int,
    band_order: list[str] | None = None,
) -> list[dict]:
    """Enumerate every feasible allocation and score its two metrics."""
    order = band_order or list(readings)
    raw_plans = enumerate_plans(order, stock, tray_positions)
    return [evaluate_plan(
        {b: p[b] for b in order}, readings, required_clean, order,
    ) for p in raw_plans]


def mark_dominated(plans: list[dict]) -> list[dict]:
    """Tag plans strictly worse on BOTH metrics than another plan.

    Both ``confidence`` and ``expected_sticky_groups`` are maximisation
    objectives (clean-cake assurance and learning exposure).  A plan is
    pruned iff some other plan has strictly greater values on both.
    """
    for i, plan in enumerate(plans):
        dominated = False
        for j, other in enumerate(plans):
            if i == j:
                continue
            if (
                other["confidence"] > plan["confidence"]
                and other["expected_sticky_groups"] > plan["expected_sticky_groups"]
            ):
                dominated = True
                break
        plan["dominated"] = dominated
    return plans


def frontier(plans: list[dict]) -> list[dict]:
    """Return the non-dominated (Pareto) plans in a stable order."""
    return [p for p in mark_dominated(plans) if not p["dominated"]]


def select_recommended(
    frontier_plans: list[dict],
    confidence_threshold: float,
) -> dict | None:
    """Pick the workshop's working plan.

    The mentor's floor is the confidence threshold; among frontier plans that
    clear it, maximise expected sticky-group exposure (the learning goal),
    then confidence, then a deterministic balanced-count tie break.
    """
    eligible = [p for p in frontier_plans if p["confidence"] + EPS >= confidence_threshold]
    if not eligible:
        return None

    def key(p: dict):
        counts = tuple(line["pieces"] for line in p["lines"])
        return (
            round(p["expected_sticky_groups"], 12),
            round(p["confidence"], 12),
            -sum(abs(c - (p["total_pieces"] / max(1, len(counts)))) for c in counts),
            counts,
        )

    return sorted(eligible, key=key, reverse=True)[0]


def threshold_gate(plan: dict, confidence_threshold: float) -> bool:
    return plan["confidence"] + EPS >= confidence_threshold
