"""Bounded internal page pipelines; the production composition never imports this."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import hashlib
import math
import threading
import time

from .coordination_contracts import CoordinationError, DeferredWithoutIntent, integer
from .durable_dispatch import CALLER
from .durable_qwen_adapter import DurableQwenVisionAdapter, configuration_digest
from .orchestration import AdapterRequestError, PageExtractionRequest
from .pdf_render_worker import render_page
from .qwen_vision_adapter import _HTTP_CAPACITY
from averon_import.services.ocr.qwen_vision_client import QwenVisionError, _HttpsTransport, validate_user_context


@dataclass(frozen=True)
class WorkerLimits:
    workers: int = 1
    http: int = 1
    page_slots: int = 10
    resident_budget_bytes: int = 128 * 1024 * 1024
    peak_page_bytes: int = 128 * 1024 * 1024
    claim_timeout_s: float = 30.0

    def __post_init__(self):
        for value in (self.workers, self.http, self.page_slots,
                      self.resident_budget_bytes, self.peak_page_bytes):
            integer(value, minimum=1)
        if max(self.workers, self.http, self.page_slots) > 10:
            raise CoordinationError("scheduler_capacity_invalid")
        if (self.resident_budget_bytes < self.peak_page_bytes
                or type(self.claim_timeout_s) not in (int, float)
                or not math.isfinite(self.claim_timeout_s) or self.claim_timeout_s <= 0):
            raise CoordinationError("scheduler_capacity_invalid")


class StartPacer:
    """Reserve the next start, but charge its spacing only at actual dispatch.

    The pending handoff is held across reserve and gate. A delayed gate cannot
    let another page book an earlier admission and bunch the eventual POSTs.
    B1 remains the rolling RPM/TPM and financial authority.
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._next = {}
        self._pending = set()

    def try_acquire(self, policies):
        with self._lock:
            now = time.monotonic()
            self._next = {key: value for key, value in self._next.items()
                          if value > now or key in self._pending}
            keys = tuple(policy["scope_id"] for policy in policies)
            if len(set(self._next) | set(keys)) > 4096:
                raise CoordinationError("scheduler_quota_cache_bound")
            if any(key in self._pending or self._next.get(key, 0) > now for key in keys):
                return None
            self._pending.update(keys)
            return _StartLease(self, tuple(policies))

    def restore(self, scope_id, delay_s):
        with self._lock:
            self._next[scope_id] = max(self._next.get(scope_id, 0), time.monotonic() + delay_s)


class _StartLease:
    def __init__(self, pacer, policies):
        self.pacer, self.policies, self.started, self.closed = pacer, policies, False, False

    def mark_start(self):
        with self.pacer._lock:
            if self.closed or self.started:
                raise CoordinationError("scheduler_start_permit_used")
            now = time.monotonic()
            for policy in self.policies:
                key = policy["scope_id"]
                self.pacer._next[key] = now + policy["window_ms"] / 1000 / policy["requests"]
                self.pacer._pending.discard(key)
            self.started = True

    def close(self):
        with self.pacer._lock:
            if not self.closed:
                if not self.started:
                    for policy in self.policies:
                        self.pacer._pending.discard(policy["scope_id"])
                self.closed = True


@dataclass(frozen=True)
class PageWorkerResult:
    state: str
    code: str | None = None
    http_status: int | None = None
    retry_after_s: float | None = None
    reserve_units: int | None = None


class PageWorkerPool:
    def __init__(self, dispatcher, resolver, limits, metrics, *, offline_testing=False, renderer=None):
        self.dispatcher, self.resolver, self.limits, self.metrics = dispatcher, resolver, limits, metrics
        self.offline_testing = offline_testing
        # The test-only parallel path must be explicitly requested. Live
        # admission and send width are clamped independently of operator config.
        self.admission = (min(limits.workers, limits.page_slots,
            limits.resident_budget_bytes // limits.peak_page_bytes) if offline_testing else 1)
        with dispatcher.ledger._connection() as connection:
            b1 = connection.execute("SELECT global_concurrency FROM meta WHERE id=1").fetchone()[0]
        self.send_width = min(limits.http, b1, self.admission) if offline_testing else 1
        self.current_send_width = self.send_width
        self._desired_width = self.send_width
        self._successes = 0
        self._send_slots = asyncio.Semaphore(self.send_width)
        self._scope_slots = {}
        self._render_slot = asyncio.Semaphore(1)
        self._renderer = renderer or render_page
        self._executor = ThreadPoolExecutor(max_workers=self.send_width, thread_name_prefix="durable-page")
        self.pacer = StartPacer()
        self._restored_scopes = set()

    def restore_start_spacing(self, policies):
        missing = [policy for policy in policies if policy["scope_id"] not in self._restored_scopes]
        if not missing:
            return
        with self.dispatcher.ledger._transaction(self.dispatcher._owner) as (connection, stamp, meta):
            for policy in missing:
                latest = 0
                for row in connection.execute(
                    "SELECT a.ended_boot_id,a.ended_ms FROM attempt_quota_reservations q"
                    " JOIN attempts a USING(attempt_id) WHERE q.quota_scope_id=? AND a.state='terminal'",
                    (policy["scope_id"],)):
                    latest = max(latest, row["ended_ms"] if row["ended_boot_id"] == stamp.boot_id
                                 else meta["boot_started_ms"])
                # End time is a conservative upper bound on the unknown old
                # HTTP start, including across a host reboot. Never backdate it.
                spacing_ms = policy["window_ms"] / policy["requests"]
                self.pacer.restore(policy["scope_id"], max(0, (latest + spacing_ms - stamp.milliseconds) / 1000))
                self._restored_scopes.add(policy["scope_id"])

    def validate_adapter(self, adapter, job):
        if type(adapter) is not DurableQwenVisionAdapter or adapter.dispatcher is not self.dispatcher:
            raise CoordinationError("durable_composition_mismatch")
        if self.offline_testing and isinstance(adapter.client._transport, _HttpsTransport):
            raise CoordinationError("scheduler_fake_transport_required")
        grant = adapter.dispatch_binding
        execution = job.execution
        descriptor = adapter.descriptor
        if (grant.run != job.run or grant.binding != job.binding or grant.pricing != job.config.pricing
                or job.run.config_digest != configuration_digest(job.config, job.binding)
                or adapter._user_context != validate_user_context(execution.user_context)
                or (descriptor.provider_id, descriptor.model_id, descriptor.model_version,
                    descriptor.schema_version, descriptor.prompt_version) != (
                    execution.provider_id, execution.model_id, execution.model_version,
                    execution.schema_version, execution.prompt_version)
                or adapter.client.prompt_sha256 != execution.prompt_sha256
                or (execution.dpi, execution.max_image_bytes, execution.max_image_pixels) != (
                    job.config.dpi, job.config.max_image_bytes, job.config.max_image_pixels)):
            raise CoordinationError("scheduler_snapshot_mismatch")
        caps = adapter.client.config.limits
        # Bound resident encoded image, temporary body copies and response.
        # Native raster memory stays in the one renderer child. Parsed-object
        # overhead/RSS still requires the separate target-host measurement gate.
        charge = execution.max_image_bytes + 3 * caps.max_request_bytes + caps.max_response_bytes
        if charge > self.limits.peak_page_bytes:
            raise CoordinationError("scheduler_page_memory_bound")

    async def _acquire(self, semaphore, abort, deadline):
        while not abort() and time.monotonic() < deadline:
            try:
                await asyncio.wait_for(semaphore.acquire(), timeout=0.02)
                return True
            except TimeoutError:
                pass
        return False

    async def run(self, claim, job, adapter, policies, abort):
        deadline = time.monotonic() + self.limits.claim_timeout_s
        acquired = []
        start = None
        http = False
        image = None
        try:
            self.restore_start_spacing(policies)
            if not await self._acquire(self._render_slot, abort, deadline):
                return PageWorkerResult("released", "claim_deadline" if not abort() else "scheduler_paused")
            try:
                self.metrics.change("rendering", 1)
                render_config = job.config.model_copy(update={"page_regions": {
                    page.page_number: page.crop for page in job.execution.pages if page.crop is not None}})
                image = await self._renderer(job.actor.source_path, claim.page_number,
                                             job.execution.dpi, render_config)
            finally:
                self.metrics.change("rendering", -1)
                self._render_slot.release()
            if (len(image.data) > min(job.execution.max_image_bytes, adapter.client.config.limits.max_image_bytes)
                    or image.width * image.height > min(job.execution.max_image_pixels,
                                                       adapter.client.config.limits.max_image_pixels)):
                return PageWorkerResult("failed", "image_size_limit")
            self.resolver.source_signature(job.actor)
            if abort() or time.monotonic() >= deadline:
                return PageWorkerResult("released", "scheduler_paused" if abort() else "claim_deadline")
            for key, semaphore in [("send", self._send_slots)] + [
                    (policy["scope_id"], self._scope_slots.setdefault(
                        (policy["scope_id"], policy["revision"]), asyncio.Semaphore(policy["concurrency"])))
                    for policy in sorted(policies, key=lambda item: item["scope_id"])]:
                if not await self._acquire(semaphore, abort, deadline):
                    return PageWorkerResult("released", "claim_deadline")
                acquired.append(semaphore)
            while start is None:
                if abort() or time.monotonic() >= deadline:
                    return PageWorkerResult("released", "claim_deadline")
                start = self.pacer.try_acquire(policies)
                if start is None:
                    await asyncio.sleep(0.01)
            while not _HTTP_CAPACITY.try_acquire():
                if abort() or time.monotonic() >= deadline:
                    return PageWorkerResult("released", "claim_deadline")
                await asyncio.sleep(0.01)
            http = True
            # No executor backlog: every submitted task already owns all local
            # send capacities. prepare/consume/POST/finish run on this one thread.
            future = asyncio.get_running_loop().run_in_executor(
                self._executor, self._send, claim, job, adapter, image, start, abort, deadline)
            while True:
                try:
                    return await asyncio.shield(future)
                except asyncio.CancelledError:
                    # Draining never revokes an already committed gate or frees
                    # a semaphore while its transport thread is still alive.
                    if future.done():
                        return future.result()
                except (CoordinationError, DeferredWithoutIntent):
                    raise
                except Exception:
                    raise CoordinationError("scheduler_worker_uncertain") from None
        finally:
            image = None
            if http:
                _HTTP_CAPACITY.release()
            if start is not None:
                start.close()
            for semaphore in reversed(acquired):
                semaphore.release()

    def _send(self, claim, job, adapter, image, start, abort, deadline):
        call = result = error = None
        token = CALLER.set(adapter._caller)
        try:
            if abort() or time.monotonic() >= deadline:
                return PageWorkerResult("released", "claim_deadline")
            self.resolver.source_signature(job.actor)
            request = PageExtractionRequest("pdf-sha256:" + job.run.source_digest,
                claim.page_number, image, job.run.run_id, job_claim=claim)
            estimate = adapter.estimate(image)
            if any(estimate.reserved_input_tokens + estimate.reserved_output_tokens > policy["tokens"]
                   for policy in start.policies):
                return PageWorkerResult("rejected", "quota_request_too_large")
            body = adapter.client._request_body(image.data, claim.page_number, adapter._user_context)
            call = self.dispatcher.call(adapter.client, claim.page_number,
                hashlib.sha256(body).hexdigest(), estimate, job_claim=replace(claim, job_revision=None))
            del body

            def before_gate():
                if abort() or time.monotonic() >= deadline:
                    raise QwenVisionError("cancelled_before_dispatch")
                self.resolver.source_signature(job.actor)

            def on_dispatch():
                start.mark_start()
                self.metrics.change("http_active", 1)
                self.metrics.event("http_start", claim)

            try:
                completion = adapter.client.extract(image.data, claim.page_number,
                    user_context=adapter._user_context, before_dispatch=before_gate,
                    on_dispatch=on_dispatch, dispatch_call=call)
                result = adapter._convert_completion(completion, request)
            except QwenVisionError as exc:
                if call.deferred is not None:
                    raise call.deferred
                if call.uncertain:
                    raise CoordinationError("durable_dispatch_uncertain") from None
                try:
                    result = adapter._raise_client_error(exc, request)
                except AdapterRequestError as failure:
                    error = failure
            finally:
                if start.started:
                    self.metrics.change("http_active", -1)
            state = ("not_sent" if not call.delegated else
                     "unknown" if call.response is None or not 100 <= call.response.status < 500 else "terminal")
            if not call.fresh:
                return PageWorkerResult("rejected", getattr(error, "safe_code", "dispatch_rejected"),
                                        reserve_units=(call.attempt.reserve_units
                                                       if call.attempt is not None else None))
            status = call.response.status if call.response is not None else None
            retry = None
            if status == 429:
                try:
                    header = next(value for key, value in call.response.headers.items()
                                  if key.lower() == "retry-after")
                    try:
                        retry = float(header)
                    except ValueError:
                        from email.utils import parsedate_to_datetime
                        from datetime import datetime, timezone
                        retry = max(0, (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds())
                    if not math.isfinite(retry) or retry < 0:
                        retry = None
                except (StopIteration, ValueError, TypeError, OverflowError):
                    pass
            return PageWorkerResult(state, getattr(error, "safe_code", None), status, retry)
        finally:
            try:
                if call is not None:
                    self.dispatcher.finish(call, result, error)
            finally:
                CALLER.reset(token)

    def close_idle(self):
        self._executor.shutdown(wait=True, cancel_futures=True)
        self._scope_slots.clear()
        self._restored_scopes.clear()
        self.pacer._next.clear()

    def observe(self, outcome):
        if outcome.http_status == 429:
            self._desired_width = max(1, self._desired_width - 1)
            self._successes = 0
        elif outcome.http_status is not None and 200 <= outcome.http_status < 300 and outcome.code is None:
            self._successes += 1
            if self._successes >= 8:
                self._desired_width = min(self.send_width, self._desired_width + 1)
                self._successes = 0

    def apply_adaptation_idle(self):
        self.current_send_width = self._desired_width
        self._send_slots = asyncio.Semaphore(self.current_send_width)
        self._scope_slots.clear()
        self._restored_scopes.clear()
