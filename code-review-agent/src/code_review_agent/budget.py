from __future__ import annotations

import fnmatch
import threading

from .db import DB, utcnow
from .models import BudgetEntry


class BudgetExhaustedError(Exception):
    pass


class BudgetManager:
    def __init__(
        self,
        run_id: str,
        db: DB,
        total_rmb: float,
        model_prices: dict,
        primary_model: str,
        fallback_model: str,
        high_risk_patterns: list[str],
        high_risk_keywords: list[str],
        fallback_threshold: float = 0.1,
    ):
        self._run_id = run_id
        self._db = db
        self._total_rmb = total_rmb
        self._model_prices = model_prices  # {model_name: {prompt_per_1k, ...}}
        self._primary_model = primary_model
        self._fallback_model = fallback_model
        self._high_risk_patterns = high_risk_patterns
        self._high_risk_keywords = high_risk_keywords
        self._fallback_threshold = fallback_threshold
        self._degraded = False
        # Reentrant so a held DB-write section may read `spent`/`record_spend`
        # (which re-acquire the lock) without deadlocking.
        self._lock = threading.RLock()
        self._reserved: float = 0.0

        # Load accumulated spend from DB (for resume support)
        self._spent = db.get_cumulative_cost(run_id)

    @property
    def lock(self) -> "threading.RLock":
        """Shared reentrant lock guarding budget state and DB writes; reuse it
        to serialize all mutations on the (single) sqlite connection when the
        review runs chunks concurrently."""
        return self._lock

    @property
    def spent(self) -> float:
        with self._lock:
            return self._spent

    @property
    def remaining(self) -> float:
        with self._lock:
            return max(0.0, self._total_rmb - self._spent - self._reserved)

    def usage_fraction(self) -> float:
        """Fraction of the total budget already spent (0.0–1.0+)."""
        with self._lock:
            if self._total_rmb <= 0:
                return 1.0
            return self._spent / self._total_rmb

    def _is_high_risk(self, filename: str, patch: str) -> bool:
        for pat in self._high_risk_patterns:
            if fnmatch.fnmatch(filename, pat):
                return True
        for kw in self._high_risk_keywords:
            if kw in patch:
                return True
        return False

    def check_and_route(self) -> tuple[str, bool]:
        """Return (model_to_use, should_skip).

        Uses primary by default; switches to fallback when remaining budget drops
        below 10% of total (degraded mode).
        """
        with self._lock:
            if self._spent >= self._total_rmb:
                return "", True

            remaining = max(0.0, self._total_rmb - self._spent - self._reserved)
            if not self._degraded and remaining < (self._total_rmb * self._fallback_threshold):
                self._degraded = True

            model = self._fallback_model if self._degraded else self._primary_model
            return model, False

    def reserve(self, estimated_cost: float) -> bool:
        """Atomically reserve estimated_cost against remaining budget.

        Returns True and increments _reserved if the budget has room;
        returns False without modifying state if not.
        """
        with self._lock:
            if self._total_rmb - self._spent - self._reserved < estimated_cost:
                return False
            self._reserved += estimated_cost
            return True

    def release_reservation(self, estimated_cost: float) -> None:
        """Release a previously reserved amount (call after task completes or fails)."""
        with self._lock:
            self._reserved = max(0.0, self._reserved - estimated_cost)

    def record_spend(
        self,
        tokens_prompt_uncached: int,
        tokens_prompt_cached: int,
        tokens_completion: int,
        model: str,
    ) -> float:
        prices = self._model_prices.get(model, {})
        prompt_price = prices.get("prompt_per_1k", 0.002)
        cache_read_price = prices.get("cache_read_per_1k", 0.001)
        completion_price = prices.get("completion_per_1k", 0.008)

        cost = (
            tokens_prompt_uncached / 1000 * prompt_price
            + tokens_prompt_cached / 1000 * cache_read_price
            + tokens_completion / 1000 * completion_price
        )
        with self._lock:
            self._spent += cost
            cumulative = self._spent

        entry = BudgetEntry(
            run_id=self._run_id,
            event_time=utcnow(),
            model=model,
            tokens_prompt_uncached=tokens_prompt_uncached,
            tokens_prompt_cached=tokens_prompt_cached,
            tokens_completion=tokens_completion,
            cost_rmb=cost,
            cumulative_cost_rmb=cumulative,
        )
        self._db.insert_budget_entry(entry)
        return cost

    def estimate_cost(
        self,
        input_tokens: int,
        model: str,
        output_token_ratio: float = 0.25,
        cached_input: bool = False,
    ) -> float:
        """Upper-bound cost estimate for a single call, computed BEFORE dispatch.

        When cached_input=True (pass 1+), the input is priced at the cheaper
        cache-read rate because the system+user prompt was written to the
        provider cache by pass 0. Output tokens are always priced at the full
        completion rate. Suitable as an affordability gate, not as accounting.
        """
        prices = self._model_prices.get(model, {})
        input_price = (
            prices.get("cache_read_per_1k", 0.001)
            if cached_input
            else prices.get("prompt_per_1k", 0.002)
        )
        completion_price = prices.get("completion_per_1k", 0.008)
        est_output = input_tokens * max(0.0, output_token_ratio)
        return (
            input_tokens / 1000 * input_price
            + est_output / 1000 * completion_price
        )

    def can_afford(self, estimated_cost: float) -> bool:
        """Whether the remaining budget covers `estimated_cost`."""
        with self._lock:
            return (self._total_rmb - self._spent) >= estimated_cost

    def is_degraded(self) -> bool:
        with self._lock:
            return self._degraded

    def is_exhausted(self) -> bool:
        with self._lock:
            return self._spent >= self._total_rmb
