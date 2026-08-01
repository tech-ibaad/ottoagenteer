"""Spend ceilings that stop a run, rather than reporting on it afterwards.

Two levels:

* **Per run** — checked as usage accrues. An agent that has burned its budget
  is usually looping, and the next turn costs what the last one did, so the
  run is aborted rather than warned about.
* **Per day** — checked before a run starts, against the persisted run ledger.
  A day already over budget does not get to start another run.

A ceiling that is not configured is not enforced; a cost ceiling additionally
needs token prices, and says so rather than silently passing.
"""

from __future__ import annotations

from dataclasses import dataclass

import structlog

from otto.config.settings import Settings
from otto.core.errors import BudgetExceededError

logger = structlog.get_logger("otto.budget")


@dataclass(slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class BudgetGuard:
    """Enforces :class:`~otto.config.settings.BudgetSettings` for one run."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._budget = settings.budget
        self.usage = Usage()

    @property
    def cost_usd(self) -> float | None:
        return self._settings.openai.estimate_cost(
            self.usage.input_tokens, self.usage.output_tokens
        )

    def record(self, *, input_tokens: int, output_tokens: int) -> None:
        """Absolute (not incremental) usage for the run so far."""
        self.usage = Usage(input_tokens=input_tokens, output_tokens=output_tokens)

    def check(self) -> None:
        """Raise if the run has passed a ceiling.

        Raises:
            BudgetExceededError: a configured per-run ceiling was crossed.
        """
        limit = self._budget.max_tokens_per_run
        if limit is not None and self.usage.total_tokens > limit:
            raise BudgetExceededError(
                f"Run stopped: it used {self.usage.total_tokens:,} tokens, over the "
                f"{limit:,} limit (OTTO_BUDGET__MAX_TOKENS_PER_RUN). Work completed "
                f"before this point still stands.",
                context={"tokens": self.usage.total_tokens, "limit": limit},
            )
        cost_limit = self._budget.max_cost_per_run_usd
        if cost_limit is None:
            return
        cost = self.cost_usd
        if cost is None:
            logger.warning("budget_cost_limit_unenforceable", reason="no token prices configured")
            return
        if cost > cost_limit:
            raise BudgetExceededError(
                f"Run stopped: estimated cost ${cost:.4f} is over the ${cost_limit:.2f} "
                f"limit (OTTO_BUDGET__MAX_COST_PER_RUN_USD).",
                context={"cost_usd": cost, "limit_usd": cost_limit},
            )

    async def check_daily(self, spent_today_usd: float) -> None:
        """Raise before starting a run if today is already over budget."""
        limit = self._budget.max_cost_per_day_usd
        if limit is None:
            return
        if spent_today_usd >= limit:
            raise BudgetExceededError(
                f"Today's estimated spend (${spent_today_usd:.4f}) has reached the "
                f"${limit:.2f} daily limit (OTTO_BUDGET__MAX_COST_PER_DAY_USD). "
                f"Raise the limit or wait for tomorrow.",
                context={"spent_usd": spent_today_usd, "limit_usd": limit},
            )
