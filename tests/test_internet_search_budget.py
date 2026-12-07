from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest

from averon_import.services.sourcing.internet_search_budget import (
    PageAttemptBudget,
    PageAttemptLimitExceeded,
    SearchBudgetExceeded,
    SearchBudgetUnavailable,
    SearchOperationBudget,
)


def test_unknown_search_attempt_remains_charged_and_rerun_uses_daily_budget(tmp_path):
    ledger = SearchOperationBudget(tmp_path / "search-budget.sqlite3", today=lambda: date(2026, 12, 7))
    first = ledger.reserve_attempt("run-a", per_job_limit=4, daily_limit=2)
    # Simulate a timeout/crash before the outcome can be recorded.
    second = ledger.reserve_attempt("run-b", per_job_limit=4, daily_limit=2)
    ledger.record_outcome(second, "completed")

    assert ledger.usage() == (2, 1)
    with pytest.raises(SearchBudgetExceeded):
        ledger.reserve_attempt("rerun-c", per_job_limit=4, daily_limit=2)


def test_per_job_search_limit_is_atomic_and_daily_limit_is_cross_job(tmp_path):
    ledger = SearchOperationBudget(tmp_path / "search-budget.sqlite3", today=lambda: date(2026, 12, 7))
    for _ in range(2):
        ledger.reserve_attempt("run-a", per_job_limit=2, daily_limit=10)
    with pytest.raises(SearchBudgetExceeded):
        ledger.reserve_attempt("run-a", per_job_limit=2, daily_limit=10)
    assert ledger.usage(run_id="run-a") == (2, 2)


def test_concurrent_jobs_cannot_overreserve_the_server_day_cap(tmp_path):
    ledger = SearchOperationBudget(tmp_path / "search-budget.sqlite3", today=lambda: date(2026, 12, 7))

    def reserve(index):
        try:
            return ledger.reserve_attempt(f"run-{index}", per_job_limit=4, daily_limit=3)
        except SearchBudgetExceeded:
            return None

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(reserve, range(12)))
    assert sum(result is not None for result in results) == 3
    assert ledger.usage() == (3, 3)


def test_search_api_rate_slots_are_serialized_across_concurrent_jobs(tmp_path):
    now = [100.0]
    sleep_lock = __import__("threading").Lock()

    def clock():
        return now[0]

    def sleep(seconds):
        with sleep_lock:
            now[0] += seconds

    ledger = SearchOperationBudget(
        tmp_path / "search-budget.sqlite3", today=lambda: date(2026, 12, 7),
        clock=clock, sleep=sleep,
    )
    reservations = [
        ledger.reserve_attempt(f"run-{index}", per_job_limit=4, daily_limit=4)
        for index in range(4)
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        slots = list(pool.map(ledger.wait_for_rate_slot, reservations))
    assert sorted(slots) == pytest.approx([100.0, 101.1, 102.2, 103.3])

    with pytest.raises(SearchBudgetUnavailable):
        ledger.wait_for_rate_slot(reservations[0])


def test_unavailable_ledger_fails_closed(tmp_path):
    unavailable_path = tmp_path / "not-a-database"
    unavailable_path.mkdir()
    ledger = SearchOperationBudget(unavailable_path)
    with pytest.raises(SearchBudgetUnavailable):
        ledger.reserve_attempt("run-a", per_job_limit=4, daily_limit=10)


def test_page_attempt_budget_counts_requests_and_redirects_as_one_job_total():
    budget = PageAttemptBudget(limit=2)
    budget.reserve_attempt()  # initial page request
    budget.reserve_attempt()  # redirect request
    with pytest.raises(PageAttemptLimitExceeded):
        budget.reserve_attempt()
    assert budget.count == 2
