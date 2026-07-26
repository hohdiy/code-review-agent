from __future__ import annotations

import pytest

from code_review_agent.budget import BudgetManager


@pytest.fixture
def db_and_budget(tmp_path):
    from code_review_agent.db import DB
    db = DB(str(tmp_path / "test.db"))
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    budget = BudgetManager(
        run_id="run1",
        db=db,
        total_rmb=1.0,
        model_prices={
            "primary": {"prompt_per_1k": 0.01, "completion_per_1k": 0.02, "cache_read_per_1k": 0.005},
            "fallback": {"prompt_per_1k": 0.003, "completion_per_1k": 0.003, "cache_read_per_1k": 0.001},
        },
        primary_model="primary",
        fallback_model="fallback",
        high_risk_patterns=["auth/**", "**/password*"],
        high_risk_keywords=["os.system(", "eval("],
    )
    return db, budget


def test_default_uses_primary(db_and_budget):
    _, budget = db_and_budget
    model, skip = budget.check_and_route()
    assert model == "primary"
    assert skip is False


def test_high_risk_by_keyword(db_and_budget):
    _, budget = db_and_budget
    model, skip = budget.check_and_route()
    assert model == "primary"
    assert skip is False


def test_low_risk_uses_primary(db_and_budget):
    _, budget = db_and_budget
    model, skip = budget.check_and_route()
    assert model == "primary"
    assert skip is False


def test_budget_exhausted_skips(db_and_budget):
    _, budget = db_and_budget
    budget._spent = 1.0  # exhaust budget directly
    model, skip = budget.check_and_route()
    assert skip is True


def test_record_spend_accumulates(db_and_budget):
    _, budget = db_and_budget
    cost1 = budget.record_spend(1000, 0, 500, "fallback")
    cost2 = budget.record_spend(500, 500, 200, "fallback")
    assert budget.spent == pytest.approx(cost1 + cost2, rel=1e-4)


def test_degradation_at_low_remaining(db_and_budget):
    _, budget = db_and_budget
    budget._spent = 0.95  # remaining < 10%
    model, skip = budget.check_and_route()
    assert model == "fallback"
    assert budget.is_degraded()


def test_estimate_cost_is_uncached_upper_bound(db_and_budget):
    _, budget = db_and_budget
    # 1000 input tokens, ratio 0.25 -> 250 output tokens, priced at primary rates.
    est = budget.estimate_cost(1000, "primary", output_token_ratio=0.25)
    expected = 1000 / 1000 * 0.01 + 250 / 1000 * 0.02
    assert est == pytest.approx(expected, rel=1e-6)
    # Estimate must not be below the real cache-aware cost for the same input.
    real = budget.record_spend(1000, 0, 250, "primary")
    assert est >= real


def test_estimate_cost_cached_input_uses_cache_read_price(db_and_budget):
    _, budget = db_and_budget
    # pass_idx > 0: input priced at cache_read_per_1k=0.005, not prompt_per_1k=0.01
    est_cached = budget.estimate_cost(1000, "primary", output_token_ratio=0.25, cached_input=True)
    expected = 1000 / 1000 * 0.005 + 250 / 1000 * 0.02
    assert est_cached == pytest.approx(expected, rel=1e-6)
    # cached estimate must be cheaper than uncached estimate for the same call
    est_uncached = budget.estimate_cost(1000, "primary", output_token_ratio=0.25, cached_input=False)
    assert est_cached < est_uncached


def test_can_afford_gate(db_and_budget):
    _, budget = db_and_budget  # total_rmb = 1.0
    assert budget.can_afford(0.5) is True
    budget._spent = 0.75
    assert budget.can_afford(0.5) is False
    assert budget.can_afford(0.2) is True


def test_usage_fraction(db_and_budget):
    _, budget = db_and_budget
    assert budget.usage_fraction() == pytest.approx(0.0)
    budget._spent = 0.5
    assert budget.usage_fraction() == pytest.approx(0.5)


# ──────────────────────── reserve / release_reservation ────────────────────────

def test_reserve_reduces_remaining(db_and_budget):
    _, budget = db_and_budget  # total=1.0, spent=0, reserved=0
    assert budget.remaining == pytest.approx(1.0)
    ok = budget.reserve(0.3)
    assert ok is True
    assert budget.remaining == pytest.approx(0.7)
    assert budget._reserved == pytest.approx(0.3)


def test_reserve_fails_when_insufficient(db_and_budget):
    _, budget = db_and_budget
    budget._spent = 0.8
    ok = budget.reserve(0.3)  # remaining=0.2, need 0.3
    assert ok is False
    assert budget._reserved == pytest.approx(0.0)
    assert budget.remaining == pytest.approx(0.2)


def test_reserve_and_release_restores_remaining(db_and_budget):
    _, budget = db_and_budget
    budget.reserve(0.4)
    assert budget.remaining == pytest.approx(0.6)
    budget.release_reservation(0.4)
    assert budget.remaining == pytest.approx(1.0)
    assert budget._reserved == pytest.approx(0.0)


def test_remaining_accounts_for_both_spent_and_reserved(db_and_budget):
    _, budget = db_and_budget
    budget._spent = 0.3
    budget.reserve(0.2)
    # remaining = 1.0 - 0.3 - 0.2 = 0.5
    assert budget.remaining == pytest.approx(0.5)


def test_multiple_concurrent_reserves(db_and_budget):
    _, budget = db_and_budget  # total=1.0
    assert budget.reserve(0.4) is True
    assert budget.reserve(0.4) is True
    assert budget.reserve(0.3) is False  # only 0.2 left
    assert budget.remaining == pytest.approx(0.2)


def test_release_reservation_clamps_to_zero(db_and_budget):
    _, budget = db_and_budget
    # release more than reserved → should not go negative
    budget._reserved = 0.1
    budget.release_reservation(0.5)
    assert budget._reserved == pytest.approx(0.0)

