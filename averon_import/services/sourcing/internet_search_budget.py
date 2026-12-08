"""Atomic operation-count ledger for paid Search API calls."""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable


SERVER_DAILY_SEARCH_OPERATION_CAP = 100
MAX_SEARCH_OPERATIONS_PER_JOB = 4
_OUTCOMES = frozenset({"completed", "authentication", "rate_limited", "unavailable", "timeout_unknown", "transport", "invalid_response"})


class SearchBudgetError(RuntimeError):
    code = "search_budget_error"


class SearchBudgetExceeded(SearchBudgetError):
    code = "search_budget_exceeded"


class SearchBudgetUnavailable(SearchBudgetError):
    code = "search_budget_unavailable"


class SearchExecutionDisabled(SearchBudgetError):
    code = "internet_search_disabled"


class PageAttemptLimitExceeded(RuntimeError):
    """The job exhausted its count of actual HTTP page/redirect attempts."""

    code = "page_attempt_limit_exceeded"


class SearchOperationBudget:
    """Cross-process-safe paid-operation ledger with a final start-time authorization."""

    def __init__(
        self, path: Path, *, today: Callable[[], date] | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        rate_interval_s: float = 1.1,
    ):
        if not 1.0 <= rate_interval_s <= 5.0:
            raise ValueError("invalid_search_rate_interval")
        self.path = Path(path)
        self._today = today or (lambda: datetime.now(timezone.utc).date())
        self._clock = clock
        self._sleep = sleep
        self._rate_interval_s = rate_interval_s

    @staticmethod
    def _ensure_schema(connection: sqlite3.Connection) -> None:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS internet_search_operations ("
            "id INTEGER PRIMARY KEY, utc_day TEXT NOT NULL, run_id TEXT NOT NULL, "
            "created_at TEXT NOT NULL, outcome TEXT NOT NULL DEFAULT 'pending', "
            "started_at REAL, rate_slot_at REAL)"
        )
        columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(internet_search_operations)")}
        if "started_at" not in columns:
            connection.execute("ALTER TABLE internet_search_operations ADD COLUMN started_at REAL")
            # Rows from the earlier ledger implementation were already paid
            # attempts, including those whose outcome remained unknown.
            connection.execute(
                "UPDATE internet_search_operations SET started_at=0 "
                "WHERE started_at IS NULL AND outcome NOT IN ('pending','cancelled')"
            )
        if "rate_slot_at" not in columns:
            connection.execute("ALTER TABLE internet_search_operations ADD COLUMN rate_slot_at REAL")
        connection.execute("CREATE INDEX IF NOT EXISTS ix_internet_search_day "
                           "ON internet_search_operations(utc_day)")
        connection.execute("CREATE INDEX IF NOT EXISTS ix_internet_search_run "
                           "ON internet_search_operations(run_id)")
        connection.execute("CREATE TABLE IF NOT EXISTS internet_search_rate_control ("
                           "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                           "last_started_at REAL NOT NULL, last_authorized_at REAL)")
        rate_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(internet_search_rate_control)")
        }
        if "last_authorized_at" not in rate_columns:
            connection.execute(
                "ALTER TABLE internet_search_rate_control ADD COLUMN last_authorized_at REAL"
            )

    def reserve_attempt(self, run_id: str, *, per_job_limit: int, daily_limit: int) -> int:
        if not isinstance(run_id, str) or not run_id or len(run_id) > 80:
            raise SearchBudgetUnavailable
        if type(per_job_limit) is not int or not 1 <= per_job_limit <= MAX_SEARCH_OPERATIONS_PER_JOB:
            raise SearchBudgetUnavailable
        if type(daily_limit) is not int or not 0 <= daily_limit <= SERVER_DAILY_SEARCH_OPERATION_CAP:
            raise SearchBudgetUnavailable
        effective_daily_limit = min(daily_limit, SERVER_DAILY_SEARCH_OPERATION_CAP)
        if effective_daily_limit <= 0:
            raise SearchBudgetExceeded
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(self.path, timeout=5.0, isolation_level=None) as connection:
                connection.execute("PRAGMA busy_timeout=5000")
                connection.execute("PRAGMA synchronous=FULL")
                connection.execute("BEGIN IMMEDIATE")
                self._ensure_schema(connection)
                day = self._today().isoformat()
                daily_used = connection.execute(
                    "SELECT COUNT(*) FROM internet_search_operations "
                    "WHERE utc_day=? AND outcome!='cancelled'", (day,),
                ).fetchone()[0]
                job_used = connection.execute(
                    "SELECT COUNT(*) FROM internet_search_operations "
                    "WHERE run_id=? AND outcome!='cancelled'", (run_id,),
                ).fetchone()[0]
                if daily_used >= effective_daily_limit or job_used >= per_job_limit:
                    connection.execute("ROLLBACK")
                    raise SearchBudgetExceeded
                cursor = connection.execute(
                    "INSERT INTO internet_search_operations(utc_day, run_id, created_at, outcome) "
                    "VALUES (?, ?, ?, 'pending')",
                    (day, run_id, datetime.now(timezone.utc).isoformat()),
                )
                reservation_id = int(cursor.lastrowid)
                connection.execute("COMMIT")
                return reservation_id
        except SearchBudgetError:
            raise
        except Exception as exc:
            raise SearchBudgetUnavailable from exc

    def wait_for_rate_slot(self, reservation_id: int, *, max_wait_s: float = 30.0) -> float:
        """Claim a serialized slot; the paid-operation quota is authorized later."""
        deadline = self._clock() + max_wait_s
        while True:
            try:
                with sqlite3.connect(self.path, timeout=5.0, isolation_level=None) as connection:
                    connection.execute("PRAGMA busy_timeout=5000")
                    connection.execute("BEGIN IMMEDIATE")
                    self._ensure_schema(connection)
                    row = connection.execute(
                        "SELECT rate_slot_at, started_at, outcome FROM internet_search_operations WHERE id=?",
                        (int(reservation_id),),
                    ).fetchone()
                    if row is None or row[0] is not None or row[1] is not None or row[2] != "pending":
                        connection.execute("ROLLBACK")
                        raise SearchBudgetUnavailable
                    previous = connection.execute(
                        "SELECT last_started_at FROM internet_search_rate_control WHERE singleton=1",
                    ).fetchone()
                    now = self._clock()
                    next_start = float(previous[0]) + self._rate_interval_s if previous else now
                    if next_start <= now:
                        connection.execute(
                            "INSERT INTO internet_search_rate_control(singleton,last_started_at) VALUES(1,?) "
                            "ON CONFLICT(singleton) DO UPDATE SET last_started_at=excluded.last_started_at",
                            (now,),
                        )
                        connection.execute(
                            "UPDATE internet_search_operations SET rate_slot_at=? WHERE id=?",
                            (now, int(reservation_id)),
                        )
                        connection.execute("COMMIT")
                        return now
                    connection.execute("ROLLBACK")
                    wait_s = min(next_start - now, deadline - now)
            except SearchBudgetError:
                raise
            except Exception as exc:
                raise SearchBudgetUnavailable from exc
            if wait_s <= 0:
                raise SearchBudgetUnavailable
            self._sleep(wait_s)

    def authorize_attempt(
        self, reservation_id: int, *, per_job_limit: int, daily_limit: int,
        before_authorize: Callable[[], None] | None = None, max_wait_s: float = 30.0,
    ) -> int:
        """Atomically authorize and count an operation on its actual start UTC day."""

        if type(per_job_limit) is not int or not 1 <= per_job_limit <= MAX_SEARCH_OPERATIONS_PER_JOB:
            raise SearchBudgetUnavailable
        if type(daily_limit) is not int or not 0 <= daily_limit <= SERVER_DAILY_SEARCH_OPERATION_CAP:
            raise SearchBudgetUnavailable
        effective_daily_limit = min(daily_limit, SERVER_DAILY_SEARCH_OPERATION_CAP)
        if not isinstance(max_wait_s, (int, float)) or not 0 < max_wait_s <= 60:
            raise SearchBudgetUnavailable
        deadline = self._clock() + float(max_wait_s)
        while True:
            if before_authorize is not None:
                before_authorize()
            wait_s = 0.0
            try:
                with sqlite3.connect(self.path, timeout=5.0, isolation_level=None) as connection:
                    connection.execute("PRAGMA busy_timeout=5000")
                    connection.execute("PRAGMA synchronous=FULL")
                    connection.execute("BEGIN IMMEDIATE")
                    if before_authorize is not None:
                        # Recheck after the cross-process write lock is acquired:
                        # the emergency gate may have changed while waiting.
                        before_authorize()
                    self._ensure_schema(connection)
                    row = connection.execute(
                        "SELECT utc_day, run_id, started_at, rate_slot_at, outcome "
                        "FROM internet_search_operations WHERE id=?",
                        (int(reservation_id),),
                    ).fetchone()
                    if row is None or row[2] is not None or row[3] is None or row[4] != "pending":
                        connection.execute("ROLLBACK")
                        raise SearchBudgetUnavailable

                    now = self._clock()
                    control = connection.execute(
                        "SELECT last_authorized_at FROM internet_search_rate_control WHERE singleton=1",
                    ).fetchone()
                    last_authorized = float(control[0]) if control and control[0] is not None else None
                    required_start = float(row[3])
                    if last_authorized is not None:
                        required_start = max(
                            required_start, last_authorized + self._rate_interval_s + 1e-6,
                        )
                    if now < required_start:
                        connection.execute("ROLLBACK")
                        wait_s = required_start - now
                    else:
                        # The UTC day and final send authorization share one
                        # SQLite write transaction across all process workers.
                        day = self._today().isoformat()
                        current_run_id = str(row[1])
                        daily_used = connection.execute(
                            "SELECT COUNT(*) FROM internet_search_operations "
                            "WHERE utc_day=? AND id!=? AND outcome!='cancelled'",
                            (day, int(reservation_id)),
                        ).fetchone()[0]
                        job_used = connection.execute(
                            "SELECT COUNT(*) FROM internet_search_operations "
                            "WHERE run_id=? AND id!=? AND outcome!='cancelled'",
                            (current_run_id, int(reservation_id)),
                        ).fetchone()[0]
                        if effective_daily_limit <= daily_used or per_job_limit <= job_used:
                            connection.execute(
                                "UPDATE internet_search_operations SET outcome='cancelled' "
                                "WHERE id=? AND outcome='pending' AND started_at IS NULL",
                                (int(reservation_id),),
                            )
                            connection.execute("COMMIT")
                            raise SearchBudgetExceeded
                        updated = connection.execute(
                            "UPDATE internet_search_operations SET utc_day=?, started_at=?, outcome='unknown' "
                            "WHERE id=? AND outcome='pending' AND started_at IS NULL",
                            (day, now, int(reservation_id)),
                        )
                        if updated.rowcount != 1:
                            connection.execute("ROLLBACK")
                            raise SearchBudgetUnavailable
                        connection.execute(
                            "INSERT INTO internet_search_rate_control"
                            "(singleton,last_started_at,last_authorized_at) VALUES(1,?,?) "
                            "ON CONFLICT(singleton) DO UPDATE SET "
                            "last_started_at=MAX(last_started_at,excluded.last_started_at), "
                            "last_authorized_at=excluded.last_authorized_at",
                            (now, now),
                        )
                        connection.execute("COMMIT")
                        return int(reservation_id)
            except SearchBudgetError:
                raise
            except Exception as exc:
                raise SearchBudgetUnavailable from exc

            remaining = deadline - self._clock()
            if remaining <= 0:
                raise SearchBudgetUnavailable
            self._sleep(min(wait_s, remaining))

    def cancel_attempt(self, reservation_id: int) -> None:
        """Release a reservation that was stopped before any paid request began."""

        try:
            with sqlite3.connect(self.path, timeout=5.0, isolation_level=None) as connection:
                connection.execute("PRAGMA busy_timeout=5000")
                connection.execute(
                    "UPDATE internet_search_operations SET outcome='cancelled' "
                    "WHERE id=? AND outcome='pending' AND started_at IS NULL",
                    (int(reservation_id),),
                )
        except Exception as exc:
            raise SearchBudgetUnavailable from exc

    def record_outcome(self, reservation_id: int, outcome: str) -> None:
        """Refine diagnostics only; the reservation always remains in the count."""
        if outcome not in _OUTCOMES:
            outcome = "invalid_response"
        try:
            with sqlite3.connect(self.path, timeout=5.0, isolation_level=None) as connection:
                connection.execute("PRAGMA busy_timeout=5000")
                connection.execute(
                    "UPDATE internet_search_operations SET outcome=? WHERE id=?",
                    (outcome, int(reservation_id)),
                )
        except Exception:
            # The committed 'unknown' row already protects the budget. A
            # failed post-request annotation can never free a reservation.
            return

    def usage(self, *, run_id: str | None = None) -> tuple[int, int]:
        """Return current UTC-day (used, unknown) counts for server diagnostics."""
        day = self._today().isoformat()
        try:
            with sqlite3.connect(self.path, timeout=5.0) as connection:
                if run_id is None:
                    used, unknown = connection.execute(
                        "SELECT COUNT(*), SUM(CASE WHEN outcome IN ('unknown','timeout_unknown') THEN 1 ELSE 0 END) "
                        "FROM internet_search_operations WHERE utc_day=? AND started_at IS NOT NULL", (day,),
                    ).fetchone()
                else:
                    used, unknown = connection.execute(
                        "SELECT COUNT(*), SUM(CASE WHEN outcome IN ('unknown','timeout_unknown') THEN 1 ELSE 0 END) "
                        "FROM internet_search_operations WHERE utc_day=? AND run_id=? "
                        "AND started_at IS NOT NULL", (day, run_id),
                    ).fetchone()
                return int(used or 0), int(unknown or 0)
        except Exception as exc:
            raise SearchBudgetUnavailable from exc


class PageAttemptBudget:
    """Thread-safe per-run counter for page requests, redirects, and failures."""

    def __init__(self, limit: int):
        if type(limit) is not int or not 0 <= limit <= 20:
            raise ValueError("invalid_page_attempt_limit")
        self.limit = limit
        self._count = 0
        self._lock = threading.Lock()

    @property
    def count(self) -> int:
        with self._lock:
            return self._count

    def reserve_attempt(self) -> None:
        with self._lock:
            if self._count >= self.limit:
                raise PageAttemptLimitExceeded
            self._count += 1
