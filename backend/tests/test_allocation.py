"""Pure checks for the Bayesian tray-allocation engine."""

import math

from domain.allocation import (
    BandReading,
    enumerate_plans,
    evaluate_plan,
    frontier,
    mark_dominated,
    plan_candidates,
    select_recommended,
)


READINGS = {
    "G36-40": BandReading("G36-40", total=10, stuck=3),
    "G41-45": BandReading("G41-45", total=12, stuck=1),
}
ORDER = ["G36-40", "G41-45"]


def test_beta_posterior_uses_beta_one_one_prior():
    r = BandReading("B", total=10, stuck=3)
    assert r.stick_posterior == (4.0, 8.0)
    assert r.clean_posterior == (8.0, 4.0)
    assert math.isclose(r.posterior_mean_stick_rate, 4 / 12, rel_tol=1e-12)


def test_enumeration_fills_exact_positions_with_stock_caps():
    plans = enumerate_plans(ORDER, {"G36-40": 3, "G41-45": 5}, 6)
    # x36 in [max(0,6-5)=1, min(3,6)=3] -> (1,5),(2,4),(3,3): three plans
    assert len(plans) == 3
    assert all(sum(p.values()) == 6 for p in plans)
    assert all(p["G36-40"] <= 3 and p["G41-45"] <= 5 for p in plans)
    assert enumerate_plans(ORDER, {"G36-40": 0, "G41-45": 0}, 1) == []


def test_confidence_is_between_zero_and_one_and_monotone_in_required():
    plan = evaluate_plan({"G36-40": 4, "G41-45": 8}, READINGS, 9, ORDER)
    assert 0.0 <= plan["confidence"] <= 1.0
    lo = evaluate_plan({"G36-40": 4, "G41-45": 8}, READINGS, 8, ORDER)
    hi = evaluate_plan({"G36-40": 4, "G41-45": 8}, READINGS, 10, ORDER)
    assert lo["confidence"] > plan["confidence"] > hi["confidence"]


def test_confidence_matches_monte_carlo_within_tolerance():
    import numpy as np

    plan = evaluate_plan({"G36-40": 4, "G41-45": 8}, READINGS, 9, ORDER)
    rng = np.random.default_rng(42)
    reps = 200_000
    clean_total = np.zeros(reps, dtype=int)
    for band, pieces in (("G36-40", 4), ("G41-45", 8)):
        r = READINGS[band]
        a, b = r.stick_posterior
        p_stick = rng.beta(a, b, reps)
        stuck = rng.binomial(pieces, p_stick)
        clean_total += pieces - stuck
    mc = float((clean_total >= 9).mean())
    assert abs(plan["confidence"] - mc) < 0.01


def test_expected_sticky_groups_is_sum_of_band_predictive_risks():
    plan = evaluate_plan({"G36-40": 4, "G41-45": 8}, READINGS, 9, ORDER)
    assert math.isclose(
        plan["expected_sticky_groups"],
        plan["per_band"][0]["probability_band_sticks"]
        + plan["per_band"][1]["probability_band_sticks"],
        rel_tol=1e-12,
    )
    assert 0.0 <= plan["expected_sticky_groups"] <= 2.0


def test_dominance_prunes_only_strictly_worse_on_both_metrics():
    plans = plan_candidates(READINGS, {"G36-40": 12, "G41-45": 12}, 12, 9, ORDER)
    mark_dominated(plans)
    # The all-G41 plan (0,12) has the highest confidence of the set but low
    # sticky exposure; it must survive because no plan beats it on both.
    by_counts = {tuple(line["pieces"] for line in p["lines"]): p for p in plans}
    assert by_counts[(0, 12)]["dominated"] is False
    # Extreme all-G36 plan is worse than (0,12) on both metrics.
    assert by_counts[(12, 0)]["dominated"] is True
    fr = frontier(plans)
    assert all(not p["dominated"] for p in fr)
    assert len(fr) == 6


def test_recommended_respects_confidence_floor():
    plans = frontier(
        plan_candidates(READINGS, {"G36-40": 12, "G41-45": 12}, 12, 9, ORDER)
    )
    rec = select_recommended(plans, 0.80)
    assert rec is not None and rec["confidence"] >= 0.80 - 1e-12
    assert tuple(line["pieces"] for line in rec["lines"]) == (2, 10)
    assert select_recommended(plans, 0.95) is None


def test_empty_band_allocation_has_zero_risk_and_no_clean_cakes():
    plan = evaluate_plan({"G36-40": 0, "G41-45": 0}, READINGS, 1, ORDER)
    # required_clean=1 with zero pieces -> confidence 0
    assert plan["confidence"] == 0.0
    assert plan["expected_sticky_groups"] == 0.0
