"""B3.4b internal bounded fair scheduler. Deliberately absent from live wiring."""
from __future__ import annotations

import asyncio
from collections import Counter, deque
from dataclasses import dataclass, replace
import inspect
import json
import math
import threading
import time

from .coordination import _now_iso
from .coordination_contracts import CoordinationError, DeferredWithoutIntent
from .dispatch import PAGE_CAPACITY
from .page_worker_pool import PageWorkerPool, WorkerLimits


class SchedulerMetrics:
    def __init__(self):
        self._lock = threading.Lock()
        self.counts = Counter()
        self.events = deque(maxlen=512)

    def change(self, key, amount):
        with self._lock:
            self.counts[key] += amount
            self.counts["peak_" + key] = max(self.counts["peak_" + key], self.counts[key])

    def event(self, kind, claim):
        with self._lock:
            self.events.append((kind, claim.tenant_id, claim.owner_id, claim.job_id,
                                claim.page_number, time.monotonic()))

    def snapshot(self):
        with self._lock:
            return {"counts": dict(self.counts), "events": tuple(self.events)}


@dataclass(frozen=True)
class Candidate:
    job_id: str
    page_number: int
    tenant_id: str
    owner_id: str
    user_turn: int
    job_turn: int
    policies: tuple


class SchedulerQueue:
    """Selection and fairness writes use existing schema-v2 tables only."""
    _scan_batch = 64

    def __init__(self, store, owner, *, allowed_tenants):
        self.store, self.ledger, self.owner = store, store.ledger, owner
        self.tenants = tuple(sorted(allowed_tenants))
        self.tenant_sql = ",".join("?" for _tenant in self.tenants)

    @staticmethod
    def _cursor(job):
        return (job["user_turn"], job["tenant_id"], job["owner_id"],
                job["last_document_turn"], job["job_id"])

    def _candidate_batch(self, connection, cursor):
        sql = (
            "SELECT j.job_id,j.tenant_id,j.owner_id,j.run_id,j.last_document_turn,"
            "s.binding_json,COALESCE(u.last_turn,0) AS user_turn FROM durable_jobs j"
            " JOIN documents d USING(tenant_id,document_id)"
            " JOIN durable_job_snapshots s USING(snapshot_id)"
            " LEFT JOIN durable_scheduler_users u USING(tenant_id,owner_id)"
            " WHERE j.state IN ('queued','running') AND j.execution_state='ready'"
            f" AND j.tenant_id IN ({self.tenant_sql})"
            " AND d.active_run_id=j.run_id AND d.generation=j.generation"
            " AND (j.authorized_owner_epoch IS NULL OR j.authorized_owner_epoch<=?)"
            " AND (j.state='queued' OR j.authorized_owner_epoch=?)"
        )
        params = [*self.tenants, self.owner.epoch, self.owner.epoch]
        if cursor is not None:
            sql += " AND (COALESCE(u.last_turn,0),j.tenant_id,j.owner_id,j.last_document_turn,j.job_id)>(?,?,?,?,?)"
            params.extend(cursor)
        sql += " ORDER BY COALESCE(u.last_turn,0),j.tenant_id,j.owner_id,j.last_document_turn,j.job_id LIMIT ?"
        params.append(self._scan_batch)
        return connection.execute(sql, params).fetchall()

    def _candidate_for_job(self, connection, stamp, meta, job, excluded_scopes=()):
        # Two ordered index seeks, rather than scanning/sorting every page.
        pages = []
        for state in ("queued", "quota_wait"):
            page = connection.execute(
                "SELECT p.page_number FROM durable_job_pages p INDEXED BY durable_ready_pages"
                " WHERE p.state=? AND p.job_id=? AND p.attempt_id IS NULL"
                " AND NOT EXISTS(SELECT 1 FROM attempts a WHERE a.run_id=p.run_id"
                " AND a.page_number=p.page_number) ORDER BY p.page_number LIMIT 1",
                (state, job["job_id"])).fetchone()
            if page is not None:
                pages.append(page[0])
        if not pages:
            return None
        binding = json.loads(job["binding_json"])
        billing = connection.execute("SELECT * FROM billing_scopes WHERE scope_id=?",
                                     (binding["billing_scope_id"],)).fetchone()
        policies = tuple(dict(connection.execute("SELECT * FROM quota_scopes WHERE scope_id=?",
            (scope,)).fetchone()) for scope in binding["quota_scope_ids"])
        if billing is None or billing["blocked"] or any(policy["blocked"] for policy in policies):
            self._block(connection, job["job_id"], "needs_reconciliation")
            return None
        if any(policy["scope_id"] in excluded_scopes for policy in policies):
            return None
        spent, held = self.ledger._liability(connection, "billing_scope_id", billing["scope_id"])
        liability = spent + held + billing["opening_spent_units"] + billing["opening_held_units"]
        if liability >= billing["ceiling_units"]:
            # A live B1 intent can settle below its reserve and free capacity.
            # Wait for that durable result before calling the budget exhausted.
            if not self._has_live_intent(connection, "billing_scope_id", billing["scope_id"]):
                self._block(connection, job["job_id"], "billing_budget_exhausted")
            return None
        for policy in policies:
            requests, tokens, inflight = self.ledger._quota_usage(connection, policy, stamp, meta)
            if requests >= policy["requests"] or tokens >= policy["tokens"] or inflight >= policy["concurrency"]:
                return None
        return Candidate(job["job_id"], min(pages), job["tenant_id"], job["owner_id"],
            job["user_turn"], job["last_document_turn"], policies)

    @staticmethod
    def _has_live_intent(connection, column, identity):
        if column not in ("billing_scope_id", "run_id"):
            raise CoordinationError("scheduler_budget_scope_invalid")
        return connection.execute(f"SELECT 1 FROM attempts WHERE {column}=? AND state='intent'"
                                  " AND actual_units IS NULL LIMIT 1", (identity,)).fetchone() is not None

    def _candidates(self, connection, stamp, meta, excluded, excluded_scopes, cursor, limit):
        rows = self._candidate_batch(connection, cursor)
        result = []
        last = cursor
        for job in rows:
            last = self._cursor(job)
            if job["job_id"] in excluded:
                continue
            candidate = self._candidate_for_job(connection, stamp, meta, job, excluded_scopes)
            if candidate is not None:
                result.append(candidate)
                if len(result) >= limit:
                    break
        return result, last, len(rows) == self._scan_batch

    def candidates(self, excluded=(), *, limit=64, excluded_scopes=()):
        if type(limit) is not int or not 1 <= limit <= 64:
            raise CoordinationError("scheduler_candidate_limit_invalid")
        excluded_scopes = frozenset(excluded_scopes)
        result, cursor = [], None
        while len(result) < limit:
            with self.ledger._transaction(self.owner) as (connection, stamp, meta):
                batch, cursor, more = self._candidates(
                    connection, stamp, meta, excluded, excluded_scopes, cursor, limit - len(result))
            result.extend(batch)
            if not more:
                break
        return result

    def budget_failure_is_temporary(self, job_id, code, reserve_units):
        if code not in ("billing_budget_exhausted", "run_budget_exhausted"):
            return False
        with self.ledger._transaction(self.owner) as (connection, _stamp, _meta):
            job = connection.execute("SELECT j.run_id,s.binding_json FROM durable_jobs j"
                " JOIN durable_job_snapshots s USING(snapshot_id) WHERE j.job_id=?"
                f" AND j.tenant_id IN ({self.tenant_sql})", (job_id, *self.tenants)).fetchone()
            if job is None:
                return False
            if code == "billing_budget_exhausted":
                binding = json.loads(job["binding_json"])
                scope_id = binding["billing_scope_id"]
                scope = connection.execute("SELECT * FROM billing_scopes WHERE scope_id=?", (scope_id,)).fetchone()
                if scope is None:
                    return False
                spent, held = self.ledger._liability(connection, "billing_scope_id", scope_id)
                current = spent + held + scope["opening_spent_units"] + scope["opening_held_units"]
                fits_now = reserve_units > 0 and current + reserve_units <= scope["ceiling_units"]
                has_pending = self._has_live_intent(connection, "billing_scope_id", scope_id)
            else:
                run = connection.execute("SELECT budget_units FROM runs WHERE run_id=?", (job["run_id"],)).fetchone()
                if run is None:
                    return False
                spent, held = self.ledger._liability(connection, "run_id", job["run_id"])
                current = spent + held
                fits_now = reserve_units > 0 and current + reserve_units <= run["budget_units"]
                has_pending = self._has_live_intent(connection, "run_id", job["run_id"])
            return fits_now or has_pending

    def claim(self, candidate, actor, excluded=(), *, excluded_scopes=()):
        if candidate.job_id in excluded:
            return None
        # Recheck the persisted top choice in bounded read batches before the
        # short owner transaction. The transaction then fences that exact page.
        ready = self.candidates(excluded, limit=1, excluded_scopes=excluded_scopes)
        if not ready or (ready[0].job_id, ready[0].page_number) != (candidate.job_id, candidate.page_number):
            return None
        with self.ledger._transaction(self.owner) as (connection, stamp, meta):
            job = connection.execute(
                "SELECT j.job_id,j.tenant_id,j.owner_id,j.run_id,j.last_document_turn,s.binding_json,"
                "COALESCE(u.last_turn,0) AS user_turn FROM durable_jobs j"
                " JOIN documents d USING(tenant_id,document_id)"
                " JOIN durable_job_snapshots s USING(snapshot_id)"
                " LEFT JOIN durable_scheduler_users u USING(tenant_id,owner_id)"
                " WHERE j.job_id=? AND j.state IN ('queued','running') AND j.execution_state='ready'"
                f" AND j.tenant_id IN ({self.tenant_sql}) AND d.active_run_id=j.run_id"
                " AND d.generation=j.generation"
                " AND (j.authorized_owner_epoch IS NULL OR j.authorized_owner_epoch<=?)"
                " AND (j.state='queued' OR j.authorized_owner_epoch=?)",
                (candidate.job_id, *self.tenants, self.owner.epoch, self.owner.epoch)).fetchone()
            current = None if job is None else self._candidate_for_job(
                connection, stamp, meta, job, excluded_scopes)
            if current is None or (current.page_number != candidate.page_number
                    or current.tenant_id != candidate.tenant_id or current.owner_id != candidate.owner_id):
                return None
            claim = self.store._claim_page_for_dispatch(actor, self.owner, current.job_id,
                current.page_number, _connection=connection, _scheduler=True)
            state = connection.execute("SELECT turn_seq FROM durable_scheduler_state WHERE id=1").fetchone()
            if state is None or state[0] >= (1 << 63) - 1:
                raise CoordinationError("scheduler_turn_invalid")
            turn = state[0] + 1
            connection.execute("UPDATE durable_scheduler_state SET turn_seq=? WHERE id=1", (turn,))
            connection.execute("INSERT INTO durable_scheduler_users VALUES(?,?,?) ON CONFLICT(tenant_id,owner_id)"
                " DO UPDATE SET last_turn=excluded.last_turn", (claim.tenant_id, claim.owner_id, turn))
            connection.execute("UPDATE durable_jobs SET last_document_turn=?,revision=revision+1,updated_at=?"
                               " WHERE job_id=?", (turn, _now_iso(), claim.job_id))
            # Job revision advances for other pages too. The accepted reserve
            # seam reads it inside its transaction when this optional field is
            # None; page/cancel/owner/generation fences remain exact.
            return replace(claim, job_revision=None)

    def release(self, claim, *, state="queued", code=None):
        if state not in ("queued", "quota_wait", "failed"):
            raise CoordinationError("scheduler_release_invalid")
        with self.ledger._transaction(self.owner) as (connection, _stamp, _meta):
            changed = connection.execute(
                "UPDATE durable_job_pages SET state=?,safe_code=?,owner_epoch=NULL,revision=revision+1"
                " WHERE job_id=? AND run_id=? AND page_number=? AND candidate_attempt_id=?"
                " AND state='claimed' AND attempt_id IS NULL AND owner_epoch=? AND claim_seq=? AND revision=?"
                " AND NOT EXISTS(SELECT 1 FROM attempts WHERE run_id=? AND page_number=?)",
                (state, code, claim.job_id, claim.run_id, claim.page_number, claim.candidate_attempt_id,
                 self.owner.epoch, claim.claim_seq, claim.page_revision, claim.run_id, claim.page_number)).rowcount
            if changed:
                self.ledger._rollup_job(connection, claim.job_id)
            return bool(changed)

    def _block(self, connection, job_id, code):
        connection.execute("UPDATE durable_jobs SET state='blocked',revision=revision+1,updated_at=?"
                           f" WHERE job_id=? AND tenant_id IN ({self.tenant_sql}) AND state IN ('queued','running')",
                           (_now_iso(), job_id, *self.tenants))
        connection.execute("UPDATE durable_job_pages SET state='blocked',safe_code=?,revision=revision+1"
            " WHERE job_id=? AND state IN ('queued','quota_wait','claimed') AND attempt_id IS NULL"
            f" AND EXISTS(SELECT 1 FROM durable_jobs j WHERE j.job_id=durable_job_pages.job_id"
            f" AND j.tenant_id IN ({self.tenant_sql}))"
            " AND NOT EXISTS(SELECT 1 FROM attempts a WHERE a.run_id=durable_job_pages.run_id"
            " AND a.page_number=durable_job_pages.page_number)", (code, job_id, *self.tenants))

    def block(self, job_id, code):
        with self.ledger._transaction(self.owner) as (connection, _stamp, _meta):
            self._block(connection, job_id, code)

    def pause(self, job_id):
        with self.ledger._transaction(self.owner) as (connection, _stamp, _meta):
            connection.execute("UPDATE durable_jobs SET state='paused_restart',revision=revision+1,updated_at=?"
                f" WHERE job_id=? AND tenant_id IN ({self.tenant_sql}) AND state IN ('queued','running')"
                " AND NOT EXISTS(SELECT 1 FROM attempts a"
                " WHERE a.run_id=durable_jobs.run_id AND a.state IN ('intent','unknown'))",
                (_now_iso(), job_id, *self.tenants))

    def pause_running(self):
        with self.ledger._transaction(self.owner) as (connection, _stamp, _meta):
            connection.execute("UPDATE durable_jobs SET state='paused_restart',revision=revision+1,updated_at=?"
                f" WHERE state='running' AND authorized_owner_epoch=? AND tenant_id IN ({self.tenant_sql})"
                " AND NOT EXISTS(SELECT 1 FROM attempts a"
                " WHERE a.run_id=durable_jobs.run_id AND a.state IN ('intent','unknown'))",
                (_now_iso(), self.owner.epoch, *self.tenants))

    def diagnostic_rows(self):
        def read(connection):
            return {"jobs": dict(connection.execute(f"SELECT state,COUNT(*) FROM durable_jobs"
                        f" WHERE tenant_id IN ({self.tenant_sql}) GROUP BY state", self.tenants)),
                    "pages": dict(connection.execute("SELECT p.state,COUNT(*) FROM durable_job_pages p"
                        f" JOIN durable_jobs j USING(job_id) WHERE j.tenant_id IN ({self.tenant_sql})"
                        " GROUP BY p.state", self.tenants)),
                    "turn": connection.execute("SELECT turn_seq FROM durable_scheduler_state WHERE id=1").fetchone()[0]}
        return self.store._read(read)

    def has_pending(self):
        return self.store._read(lambda connection: connection.execute(
            "SELECT 1 FROM durable_jobs j JOIN durable_job_pages p USING(job_id)"
            " WHERE j.state IN ('queued','running') AND j.execution_state='ready'"
            f" AND j.tenant_id IN ({self.tenant_sql})"
            " AND p.state IN ('queued','quota_wait') AND p.attempt_id IS NULL LIMIT 1", self.tenants).fetchone() is not None)

    def quota_retry_delay(self, policies):
        with self.ledger._transaction(self.owner) as (connection, stamp, meta):
            remaining = []
            for policy in policies:
                for row in connection.execute(
                    "SELECT a.state,a.ended_ms,a.ended_boot_id,q.window_ms FROM attempt_quota_reservations q"
                    " JOIN attempts a USING(attempt_id) WHERE q.quota_scope_id=? AND a.state!='not_sent'",
                    (policy["scope_id"],)):
                    if row["state"] in ("intent", "unknown"):
                        return 0.05
                    ended = row["ended_ms"] if row["ended_boot_id"] == stamp.boot_id else meta["boot_started_ms"]
                    delay = (ended + max(row["window_ms"], policy["window_ms"]) - stamp.milliseconds) / 1000
                    if delay > 0:
                        remaining.append(delay)
            return max(0.01, min(remaining, default=0.1))


class BoundedFairScheduler:
    """Explicit internal composition; owns neither credentials nor the B1 lease.

    Bounded batches cap executor submissions, images and adapter registrations.
    Only a fully drained batch releases those registrations. No page is queued
    in an unbounded executor, and an uncertain/unknown page is never retried.
    """
    def __init__(self, dispatcher, store, resolver, adapter_factory, *, limits=None,
                 offline_testing=False, renderer=None, lease_acquire=None):
        if type(offline_testing) is not bool:
            raise CoordinationError("scheduler_composition_mismatch")
        if not dispatcher.job_managed or store.ledger is not dispatcher.ledger or resolver.store is not store:
            raise CoordinationError("scheduler_composition_mismatch")
        dispatcher._check()
        dispatcher._check_admission()
        with dispatcher._condition:
            if dispatcher._calls or getattr(dispatcher, "_scheduler", None) is not None:
                raise CoordinationError("scheduler_already_running")
            dispatcher._scheduler = self
        self.dispatcher, self.store, self.resolver = dispatcher, store, resolver
        self.adapter_factory, self.limits = adapter_factory, limits or WorkerLimits()
        self.lease_acquire = lease_acquire
        self.metrics = SchedulerMetrics()
        try:
            self.pool = PageWorkerPool(dispatcher, resolver, self.limits, self.metrics,
                                       offline_testing=offline_testing, renderer=renderer)
        except BaseException:
            with dispatcher._condition:
                dispatcher._scheduler = None
            raise
        self.queue = SchedulerQueue(store, dispatcher._owner, allowed_tenants=resolver.allowed_tenants)
        self.stopping = threading.Event()
        self.paused = set()
        self._active = {}
        self._backoff = {}
        self._fatal = None
        self._running = self._closed = False
        self._run_done = asyncio.Event()
        self._run_done.set()

    def diagnostics(self):
        return {**self.metrics.snapshot(), **self.queue.diagnostic_rows(),
                "admission": self.pool.admission, "send_width": self.pool.send_width,
                "adaptive_send_width": self.pool.current_send_width,
                "dispatch_calls": self.dispatcher._calls,
                "registered_clients": len(self.dispatcher._clients),
                "outstanding": len(self._active), "fatal": self._fatal, "closed": self._closed}

    async def _work(self, claim, job, adapter, policies, release_document=None):
        abort = lambda: self.stopping.is_set() or claim.job_id in self.paused
        try:
            outcome = await self.pool.run(claim, job, adapter, policies, abort)
            if outcome.state == "released":
                self.queue.release(claim, code=outcome.code)
                self._backoff[claim.job_id] = time.monotonic() + 0.1
                self.metrics.change("released", 1)
                if outcome.code == "claim_deadline":
                    self.metrics.change("claim_deadlines", 1)
            elif outcome.state == "failed":
                self.queue.release(claim, state="failed", code=outcome.code)
            elif outcome.state == "rejected":
                if outcome.code in ("ledger_busy", "job_dispatch_claim_stale", "cancelled_before_dispatch"):
                    self.queue.release(claim)
                    self._backoff[claim.job_id] = time.monotonic() + 0.1
                elif outcome.code in ("billing_budget_exhausted", "run_budget_exhausted", "request_cap_exhausted",
                                      "needs_reconciliation", "quota_request_too_large"):
                    if (outcome.code in ("billing_budget_exhausted", "run_budget_exhausted")
                            and self.queue.budget_failure_is_temporary(
                                claim.job_id, outcome.code, outcome.reserve_units or 0)):
                        # B1 refused before making an attempt. Keep the page
                        # eligible for a later B1 check after live holds settle.
                        self.queue.release(claim, code=outcome.code)
                        self._backoff[claim.job_id] = time.monotonic() + 0.25
                        self.metrics.change("budget_deferrals", 1)
                    else:
                        self.queue.block(claim.job_id, outcome.code)
                else:
                    raise CoordinationError(outcome.code or "scheduler_dispatch_rejected")
            else:
                self.metrics.change(outcome.state, 1)
                self.pool.observe(outcome)
                if outcome.code and outcome.code.startswith(("document_", "execution_")):
                    self.queue.block(claim.job_id, "source_unverified")
                if outcome.http_status == 429:
                    delay = outcome.retry_after_s
                    if delay is None:
                        delay = max((p["window_ms"] / 1000 for p in policies), default=60)
                    # Scope backoff applies to other pages, never retries this
                    # already paid/terminal page. Terminal 5xx/timeout unknown
                    # remains blocked by B1 and is never released.
                    until = time.monotonic() + delay
                    for policy in policies:
                        self._backoff[("scope", policy["scope_id"])] = until
        except DeferredWithoutIntent as exc:
            quota = exc.code == "quota_exhausted"
            self.queue.release(claim, state="quota_wait" if quota else "queued", code=exc.code)
            delay = self.queue.quota_retry_delay(policies) if quota else 0.05
            self._backoff[claim.job_id] = time.monotonic() + delay
            if quota:
                for policy in policies:
                    self._backoff[("scope", policy["scope_id"])] = time.monotonic() + delay
            self.metrics.change("deferrals", 1)
        except asyncio.CancelledError:
            self.queue.release(claim)
            raise
        except CoordinationError as exc:
            if exc.code == "ledger_busy":
                self._backoff[claim.job_id] = time.monotonic() + 0.1
                self.metrics.change("busy", 1)
            else:
                if exc.code.startswith(("document_", "execution_")):
                    self.queue.block(claim.job_id, "source_unverified")
                self._fatal = exc.code
                self.stopping.set()
        except Exception:
            # Renderer/encoding failures occur before reserve and can fail only
            # this no-attempt page. A send/settlement exception is normalized by
            # the dispatcher or is a fatal coordination error above.
            self.queue.release(claim, state="failed", code="render_failed")
            self.metrics.change("render_failures", 1)
        finally:
            try:
                self.queue.release(claim)
            except CoordinationError as exc:
                self._fatal = exc.code
                self.stopping.set()
            self.metrics.change("active_pages", -1)
            self.metrics.change("resident_bytes", -self.limits.peak_page_bytes)
            PAGE_CAPACITY.release()
            if release_document is not None:
                release_document()

    async def run_until_idle(self, *, wait_for_quota=False, max_wait_s=60.0, max_claims=None):
        if self._running or self._closed:
            raise CoordinationError("scheduler_not_idle")
        self._running = True
        self._run_done.clear()
        total = 0
        expires = time.monotonic() + max_wait_s
        busy_retries = 0
        try:
            while not self.stopping.is_set():
                adapters = []
                users = Counter()
                had_busy = False
                blocked_input = False
                try:
                    for _ in range(self.pool.admission):
                        if self.stopping.is_set() or (max_claims is not None and total >= max_claims):
                            break
                        now = time.monotonic()
                        self._backoff = {key: deadline for key, deadline in self._backoff.items() if deadline > now}
                        excluded = self.paused | {key for key in self._backoff if isinstance(key, str)}
                        excluded_scopes = {key[1] for key in self._backoff
                                           if isinstance(key, tuple) and len(key) == 2 and key[0] == "scope"}
                        candidates = self.queue.candidates(excluded, excluded_scopes=excluded_scopes)
                        active_users = len({(c.tenant_id, c.owner_id) for c in candidates})
                        cap = max(1, math.ceil(self.pool.current_send_width / max(1, active_users)))
                        excluded |= {c.job_id for c in candidates if users[c.tenant_id, c.owner_id] >= cap}
                        candidates = [c for c in candidates if c.job_id not in excluded]
                        if not candidates or not PAGE_CAPACITY.try_acquire():
                            break
                        handed_off = False
                        release_document = None
                        try:
                            candidate = candidates[0]
                            try:
                                # Source verification precedes the claim; it is
                                # not part of the claim-to-gate watchdog budget.
                                job = await asyncio.wait_for(self.resolver.load_job(job_id=candidate.job_id), 60.0)
                            except (CoordinationError, TimeoutError) as exc:
                                code = getattr(exc, "code", "document_source_unverified")
                                if code == "ledger_busy":
                                    raise
                                self.queue.block(candidate.job_id, "source_unverified")
                                self.metrics.change("blocked_inputs", 1)
                                blocked_input = True
                                continue
                            if self.stopping.is_set() or candidate.job_id in self.paused:
                                continue
                            if self.lease_acquire is not None:
                                try:
                                    release_document = self.lease_acquire(job.actor.document_id)
                                except FileNotFoundError:
                                    self.queue.block(candidate.job_id, "source_unverified")
                                    self.metrics.change("blocked_inputs", 1)
                                    blocked_input = True
                                    continue
                            try:
                                adapter = self.adapter_factory(job)
                                if inspect.isawaitable(adapter):
                                    adapter = await asyncio.wait_for(adapter, 60.0)
                                if getattr(adapter, "dispatcher", None) is self.dispatcher:
                                    adapters.append(adapter)
                            except CoordinationError as exc:
                                if exc.code == "ledger_busy":
                                    raise
                                self.queue.block(candidate.job_id, "adapter_unavailable")
                                self.metrics.change("blocked_inputs", 1)
                                blocked_input = True
                                continue
                            except Exception:
                                self.queue.block(candidate.job_id, "adapter_unavailable")
                                self.metrics.change("blocked_inputs", 1)
                                blocked_input = True
                                continue
                            # A factory failure is isolated to its job. Adapter
                            # validation protects trusted runtime composition;
                            # preserve its fail-closed path without a job block.
                            self.pool.validate_adapter(adapter, job)
                            self.dispatcher.register(adapter.client)
                            claim = self.queue.claim(candidate, job.actor, excluded,
                                                     excluded_scopes=excluded_scopes)
                            if claim is None:
                                continue
                            self.metrics.change("claims", 1)
                            self.metrics.change("active_pages", 1)
                            self.metrics.change("resident_bytes", self.limits.peak_page_bytes)
                            self.metrics.event("claim", claim)
                            task = asyncio.create_task(self._work(
                                claim, job, adapter, candidate.policies, release_document))
                            release_document = None
                            self._active[task] = claim
                            users[claim.tenant_id, claim.owner_id] += 1
                            total += 1
                            handed_off = True
                        finally:
                            if not handed_off:
                                PAGE_CAPACITY.release()
                            if release_document is not None:
                                release_document()
                except asyncio.CancelledError:
                    self.stopping.set()
                    raise
                except CoordinationError as exc:
                    if exc.code == "ledger_busy" and busy_retries < 5:
                        had_busy = True
                        busy_retries += 1
                        self.metrics.change("busy", 1)
                        await asyncio.sleep(min(0.01 * 2 ** busy_retries, 0.25))
                    else:
                        self._fatal = exc.code
                        self.stopping.set()
                finally:
                    cancelled = False
                    if self._active:
                        drain = asyncio.gather(*self._active, return_exceptions=True)
                        while not drain.done():
                            try:
                                await asyncio.shield(drain)
                            except asyncio.CancelledError:
                                self.stopping.set()
                                cancelled = True
                        for failure in drain.result():
                            if isinstance(failure, BaseException):
                                self._fatal = getattr(failure, "code", "scheduler_worker_uncertain")
                                self.stopping.set()
                        self._active.clear()
                    for adapter in adapters:
                        self.dispatcher._detach_idle(adapter.client)
                    self.pool.apply_adaptation_idle()
                    if cancelled:
                        raise asyncio.CancelledError
                for job_id in self.paused:
                    self.queue.pause(job_id)
                if len(self._backoff) > 4096:
                    self._fatal = "scheduler_backoff_bound"
                    self.stopping.set()
                if self._fatal:
                    raise CoordinationError(self._fatal)
                if max_claims is not None and total >= max_claims:
                    break
                if had_busy:
                    continue
                if blocked_input:
                    continue
                if not adapters:
                    if not wait_for_quota or not self.queue.has_pending() or time.monotonic() >= expires:
                        break
                    await asyncio.sleep(0.05)
            return self.diagnostics()
        finally:
            self._running = False
            self._run_done.set()

    async def serve(self, stop_event):
        async def watch_stop():
            while not stop_event.is_set():
                await asyncio.sleep(0.01)
            self.stopping.set()

        watcher = asyncio.create_task(watch_stop())
        try:
            while not self.stopping.is_set() and not stop_event.is_set():
                await self.run_until_idle()
                await asyncio.sleep(0.05)
        finally:
            if stop_event.is_set():
                self.stopping.set()
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass

    async def pause(self, job_id, *, grace_s=5.0):
        self.paused.add(job_id)
        tasks = [task for task, claim in self._active.items() if claim.job_id == job_id]
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=grace_s)
            if pending:
                return False
        self.queue.pause(job_id)
        return True

    async def shutdown(self, *, grace_s=5.0):
        self.stopping.set()
        try:
            await asyncio.wait_for(self._run_done.wait(), timeout=grace_s)
        except TimeoutError:
            # A live transport may still POST/settle. Retain owner/slots and
            # report bounded incomplete drain; do not release the lock to a
            # second owner or invent a financial result.
            return {"drained": False, "outstanding": len(self._active)}
        if not self._closed:
            self.queue.pause_running()
            self.pool.close_idle()
            with self.dispatcher._condition:
                self.dispatcher._scheduler = None
            self._closed = True
        return {"drained": True, "outstanding": 0}
