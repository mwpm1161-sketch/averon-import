from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest

from averon_import.services.sourcing.internet_search_budget import (
    PageAttemptBudget,
    PageAttemptLimitExceeded,
    SearchBudgetExceeded,
    SearchBudgetUnavailable,
    SearchExecutionDisabled,
    SearchOperationBudget,
)


def test_unknown_search_attempt_remains_charged_and_rerun_uses_daily_budget(tmp_path):
    now = [100.0]
    ledger = SearchOperationBudget(
        tmp_path / "search-budget.sqlite3", today=lambda: date(2026, 12, 7),
        clock=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    first = ledger.reserve_attempt("run-a", per_job_limit=4, daily_limit=2)
    ledger.wait_for_rate_slot(first)
    ledger.authorize_attempt(first, per_job_limit=4, daily_limit=2)
    # Simulate a timeout/crash before the outcome can be recorded.
    second = ledger.reserve_attempt("run-b", per_job_limit=4, daily_limit=2)
    ledger.wait_for_rate_slot(second)
    ledger.authorize_attempt(second, per_job_limit=4, daily_limit=2)
    ledger.record_outcome(second, "completed")

    assert ledger.usage() == (2, 1)
    with pytest.raises(SearchBudgetExceeded):
        ledger.reserve_attempt("rerun-c", per_job_limit=4, daily_limit=2)


def test_recorded_timeout_unknown_remains_in_unknown_usage_count(tmp_path):
    ledger = SearchOperationBudget(tmp_path / "search-budget.sqlite3", today=lambda: date(2026, 12, 7))
    reservation = ledger.reserve_attempt("run-timeout", per_job_limit=4, daily_limit=2)
    ledger.wait_for_rate_slot(reservation)
    ledger.authorize_attempt(reservation, per_job_limit=4, daily_limit=2)
    ledger.record_outcome(reservation, "timeout_unknown")

    assert ledger.usage() == (1, 1)


def test_per_job_search_limit_is_atomic_and_daily_limit_is_cross_job(tmp_path):
    ledger = SearchOperationBudget(tmp_path / "search-budget.sqlite3", today=lambda: date(2026, 12, 7))
    for _ in range(2):
        reservation = ledger.reserve_attempt("run-a", per_job_limit=2, daily_limit=10)
        ledger.wait_for_rate_slot(reservation)
        ledger.authorize_attempt(reservation, per_job_limit=2, daily_limit=10)
    with pytest.raises(SearchBudgetExceeded):
        ledger.reserve_attempt("run-a", per_job_limit=2, daily_limit=10)
    assert ledger.usage(run_id="run-a") == (2, 2)


def test_concurrent_jobs_cannot_overreserve_the_server_day_cap(tmp_path):
    now = [100.0]
    ledger = SearchOperationBudget(
        tmp_path / "search-budget.sqlite3", today=lambda: date(2026, 12, 7),
        clock=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )

    def reserve(index):
        try:
            return ledger.reserve_attempt(f"run-{index}", per_job_limit=4, daily_limit=3)
        except SearchBudgetExceeded:
            return None

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(reserve, range(12)))
    reservations = [result for result in results if result is not None]
    assert len(reservations) == 3
    assert ledger.usage() == (0, 0)
    for reservation in reservations:
        ledger.wait_for_rate_slot(reservation)
    with ThreadPoolExecutor(max_workers=3) as pool:
        started = list(pool.map(
            lambda reservation: ledger.authorize_attempt(
                reservation, per_job_limit=4, daily_limit=3,
            ),
            reservations,
        ))
    assert len(started) == 3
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
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(
            lambda reservation: ledger.authorize_attempt(
                reservation, per_job_limit=4, daily_limit=4,
            ),
            reservations,
        ))
    assert ledger.usage() == (4, 4)

    with pytest.raises(SearchBudgetUnavailable):
        ledger.wait_for_rate_slot(reservations[0])


def test_final_search_authorizations_keep_rate_interval_when_slot_owner_is_delayed(tmp_path):
    now = [100.0]
    sleep_lock = __import__("threading").Lock()

    def sleep(seconds):
        with sleep_lock:
            now[0] += seconds

    ledger = SearchOperationBudget(
        tmp_path / "search-budget.sqlite3", today=lambda: date(2026, 12, 7),
        clock=lambda: now[0], sleep=sleep,
    )
    first = ledger.reserve_attempt("run-a", per_job_limit=4, daily_limit=4)
    second = ledger.reserve_attempt("run-b", per_job_limit=4, daily_limit=4)
    assert ledger.wait_for_rate_slot(first) == pytest.approx(100.0)
    assert ledger.wait_for_rate_slot(second) == pytest.approx(101.1)

    # Both jobs have their earlier slots by the time the first send is finally
    # authorized. SQLite must space those final authorizations independently.
    now[0] = 101.1
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(
            lambda reservation: ledger.authorize_attempt(
                reservation, per_job_limit=4, daily_limit=4,
            ),
            [first, second],
        ))

    import sqlite3

    with sqlite3.connect(ledger.path) as connection:
        starts = [row[0] for row in connection.execute(
            "SELECT started_at FROM internet_search_operations ORDER BY started_at"
        )]
    assert len(starts) == 2
    assert starts[1] - starts[0] >= 1.1
    assert ledger.usage() == (2, 2)


def test_final_rate_wait_rechecks_cancellation_before_charging_attempt(tmp_path):
    now = [100.0]
    enabled = [True]

    def sleep(seconds):
        now[0] += seconds
        enabled[0] = False

    ledger = SearchOperationBudget(
        tmp_path / "search-budget.sqlite3", today=lambda: date(2026, 12, 7),
        clock=lambda: now[0], sleep=sleep,
    )
    first = ledger.reserve_attempt("run-a", per_job_limit=4, daily_limit=4)
    second = ledger.reserve_attempt("run-b", per_job_limit=4, daily_limit=4)
    ledger.wait_for_rate_slot(first)
    ledger.wait_for_rate_slot(second)
    now[0] = 101.1
    ledger.authorize_attempt(first, per_job_limit=4, daily_limit=4)

    def ensure_enabled():
        if not enabled[0]:
            raise SearchExecutionDisabled

    with pytest.raises(SearchExecutionDisabled):
        ledger.authorize_attempt(
            second, per_job_limit=4, daily_limit=4, before_authorize=ensure_enabled,
        )
    ledger.cancel_attempt(second)
    assert ledger.usage() == (1, 1)


def test_final_search_gate_is_rechecked_after_database_lock_wait(tmp_path):
    from threading import Event

    ledger = SearchOperationBudget(
        tmp_path / "search-budget.sqlite3", today=lambda: date(2026, 12, 7),
        clock=lambda: 100.0, sleep=lambda _seconds: None,
    )
    reservation = ledger.reserve_attempt("run-a", per_job_limit=4, daily_limit=4)
    ledger.wait_for_rate_slot(reservation)

    import sqlite3
    connection = sqlite3.connect(ledger.path, isolation_level=None)
    connection.execute("BEGIN IMMEDIATE")
    first_check = Event()
    checks = [0]

    def gate():
        checks[0] += 1
        if checks[0] == 1:
            first_check.set()
            return
        raise SearchExecutionDisabled

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            ledger.authorize_attempt,
            reservation,
            per_job_limit=4,
            daily_limit=4,
            before_authorize=gate,
        )
        assert first_check.wait(timeout=2)
        connection.execute("COMMIT")
        connection.close()
        with pytest.raises(SearchExecutionDisabled):
            future.result(timeout=3)

    assert checks == [2]
    ledger.cancel_attempt(reservation)
    assert ledger.usage() == (0, 0)

def test_daily_limit_is_rechecked_after_rate_wait_crosses_utc_midnight(tmp_path):
    start = date(2026, 12, 7)
    current_day = [start]
    now = [100.0]

    def sleep(seconds):
        now[0] += seconds
        current_day[0] = start + timedelta(days=1)

    ledger = SearchOperationBudget(
        tmp_path / "search-budget.sqlite3", today=lambda: current_day[0],
        clock=lambda: now[0], sleep=sleep,
    )

    first = ledger.reserve_attempt("run-before-midnight", per_job_limit=4, daily_limit=2)
    ledger.wait_for_rate_slot(first)
    ledger.authorize_attempt(first, per_job_limit=4, daily_limit=2)
    assert ledger.usage() == (1, 1)

    crossing = ledger.reserve_attempt("run-crossing-midnight", per_job_limit=4, daily_limit=2)
    # This rate wait advances the injected UTC date. The pending reservation
    # must be charged to the day on which authorization now occurs.
    ledger.wait_for_rate_slot(crossing)
    ledger.authorize_attempt(crossing, per_job_limit=4, daily_limit=2)
    assert ledger.usage() == (1, 1)

    second_today = ledger.reserve_attempt("run-second-today", per_job_limit=4, daily_limit=2)
    ledger.wait_for_rate_slot(second_today)
    ledger.authorize_attempt(second_today, per_job_limit=4, daily_limit=2)
    assert ledger.usage() == (2, 2)

    with pytest.raises(SearchBudgetExceeded):
        ledger.reserve_attempt("run-third-today", per_job_limit=4, daily_limit=2)

    current_day[0] = start
    assert ledger.usage() == (1, 1)


def test_pre_midnight_reservations_cannot_spend_more_than_new_day_cap(tmp_path):
    current_day = [date(2026, 12, 7)]
    now = [100.0]
    ledger = SearchOperationBudget(
        tmp_path / "search-budget.sqlite3", today=lambda: current_day[0],
        clock=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    pending = [
        ledger.reserve_attempt(f"run-{index}", per_job_limit=4, daily_limit=2)
        for index in range(2)
    ]

    # Both reservations were made under the old day. Their delayed starts
    # must be charged to the new day and still share its atomic cap.
    current_day[0] += timedelta(days=1)
    for reservation in pending:
        ledger.wait_for_rate_slot(reservation)
        ledger.authorize_attempt(reservation, per_job_limit=4, daily_limit=2)

    assert ledger.usage() == (2, 2)
    with pytest.raises(SearchBudgetExceeded):
        ledger.reserve_attempt("run-after-midnight", per_job_limit=4, daily_limit=2)


def test_per_job_limit_spans_utc_days_and_cancelled_pending_slots_are_not_spent(tmp_path):
    current_day = [date(2026, 12, 7)]
    now = [100.0]
    ledger = SearchOperationBudget(
        tmp_path / "search-budget.sqlite3", today=lambda: current_day[0],
        clock=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    first = ledger.reserve_attempt("run-a", per_job_limit=1, daily_limit=10)
    ledger.wait_for_rate_slot(first)
    ledger.authorize_attempt(first, per_job_limit=1, daily_limit=10)
    current_day[0] += timedelta(days=1)
    with pytest.raises(SearchBudgetExceeded):
        ledger.reserve_attempt("run-a", per_job_limit=1, daily_limit=10)
    assert ledger.usage() == (0, 0)

    # A reservation cancelled before the external call does not hold a later
    # run's daily allowance or count as an unknown paid result.
    pending = ledger.reserve_attempt("cancelled-run", per_job_limit=4, daily_limit=10)
    ledger.cancel_attempt(pending)
    assert ledger.usage(run_id="run-a") == (0, 0)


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
