"""B3.4b integration: real schema-v2/B1/gate/evidence; fake provider only."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal
import json
import sqlite3
import threading
import time
from types import SimpleNamespace
from uuid import UUID, uuid4, uuid5

import pytest

from averon_import.services.ai_first.coordination_contracts import (
    CommitReceiptUncertain, CoordinationError, DeferredWithoutIntent, canonical, rub_units,
)
from averon_import.services.ai_first.coordination import CoordinationLedger
from averon_import.services.ai_first.document_resolver import TrustedDocumentResolver
from averon_import.services.ai_first.durable_dispatch import DispatchBinding, DurableDispatcher
from averon_import.services.ai_first.durable_job_contracts import (
    ExecutionProfile, FinancialSnapshotInput, SubmissionRequest, PageSelection,
)
from averon_import.services.ai_first.durable_job_store import DurableJobStore
from averon_import.services.ai_first.durable_qwen_adapter import DurableQwenVisionAdapter
from averon_import.services.ai_first.durable_qwen_adapter import configuration_digest
from averon_import.services.ai_first.local_workflow import AIWorkspaceStore
from averon_import.services.ai_first.page_worker_pool import WorkerLimits
from averon_import.services.ai_first.private_acl import secure_private_path
from averon_import.services.ai_first.qwen_vision_adapter import QwenVisionQuotaRegistry
from averon_import.services.ai_first.scheduler import BoundedFairScheduler, SchedulerQueue
from averon_import.services.ocr.qwen_vision_client import QwenVisionClient, _PROMPT
from averon_import.services.workspace import WorkspaceService
from b32_test_support import make_case, new_generation
from test_ai_first_b34a_final_closure import closure_offline_mode
from test_ai_first_durable_dispatch import image
from test_ai_first_qwen_vision_adapter import FakeTransport, _response

pytestmark = pytest.mark.usefixtures("closure_offline_mode")


async def fake_render(_path, page, _dpi, _config):
    await asyncio.sleep(0.002)
    return image(page)


@pytest.fixture
def build(tmp_path, monkeypatch):
    cases = []

    def create(*, owners=("a",), pages=4, workers=4, http=None, memory_pages=None,
               offline=True, transport=None, renderer=fake_render, quota=None, ceiling=None,
               run_budget=None, claim_timeout=30, b1_capacity=10, isolated_scopes=False,
               tenants=None, allowed_tenants=("tenant",)):
        original_bootstrap = CoordinationLedger.bootstrap.__func__
        other_binding = None
        def bootstrap(cls, root, spec, **options):
            nonlocal other_binding
            spec = replace(spec, global_concurrency=b1_capacity)
            if isolated_scopes:
                other_binding = replace(spec.bindings[0], binding_id="binding_other",
                    billing_scope_id="billing_other", quota_scope_ids=("quota_other",))
                spec = replace(spec,
                    billings=spec.billings + (replace(spec.billings[0], scope_id="billing_other"),),
                    quotas=spec.quotas + (replace(spec.quotas[0], scope_id="quota_other"),),
                    bindings=spec.bindings + (other_binding,))
            return original_bootstrap(cls, root, spec, **options)
        with monkeypatch.context() as bootstrap_patch:
            bootstrap_patch.setattr(CoordinationLedger, "bootstrap", classmethod(bootstrap))
            case = make_case(tmp_path / str(len(cases)), pages=pages)
        cases.append(case)
        case.schedulers = []
        if quota is not None or ceiling is not None:
            with case.ledger.dispatcher_for_jobs() as owner:
                if quota:
                    case.ledger.revise_quota(owner, uuid4().hex, "quota", 1,
                        requests=quota.get("requests", 100), tokens=quota.get("tokens", 100000),
                        concurrency=quota.get("concurrency", 10), window_ms=quota.get("window_ms", 60000))
                if ceiling is not None:
                    case.ledger.revise_billing(owner, uuid4().hex, "billing", 1, rub_units(ceiling))
        workspace = WorkspaceService(case.root / "workspace")
        descriptor = case.runtime.adapter.descriptor
        profile = ExecutionProfile(descriptor.provider_id, descriptor.model_id,
            descriptor.model_version, descriptor.schema_version, descriptor.prompt_version, _PROMPT)
        jobs = []
        for index, name in enumerate(owners):
            document = workspace.create(case.pdf, {})
            secure_private_path(document.pdf_path, directory=False)
            AIWorkspaceStore(document.root).write("access.json", {
                "version": 1, "owner_id": name, "legacy_reviewer_ids": []})
            original_financial = case.financial
            if run_budget is not None:
                config = case.financial.config.model_copy(update={"max_budget_rub": Decimal(run_budget)})
                run = replace(case.financial.run, budget_units=rub_units(run_budget),
                              config_digest=configuration_digest(config, case.financial.binding))
                case.financial = FinancialSnapshotInput(run, config, case.financial.binding)
                case.current_financial = case.financial
            if tenants is not None:
                case.financial = replace(case.financial, run=replace(case.financial.run, tenant_id=tenants[index]))
            if isolated_scopes and name == "b":
                case.financial = FinancialSnapshotInput(case.financial.run, case.financial.config, other_binding)
            actor, run = new_generation(case, document_id=document.document_id, owner=name,
                                         source_path=document.pdf_path)
            request = SubmissionRequest(uuid4().hex, actor.document_id,
                tuple(PageSelection(n) for n in range(1, pages + 1)), "")
            receipt = case.backend.submit(actor, request, financial=case.current_financial, execution_profile=profile)
            jobs.append((receipt, actor))
            case.financial = original_financial
        case.jobs, case.workspace = jobs, workspace
        case.transport = transport or FakeTransport()
        case.transport_by_owner = {}
        case.schedulers = []

        def open_scheduler():
            dispatcher = DurableDispatcher(case.root / "ledger", installation_id=case.installation_id,
                evidence_root=case.root / "evidence", enabled=True, job_managed=True,
                schema_version=2, maintenance_root=case.control)
            store = DurableJobStore(dispatcher.ledger, case.execution_store)
            resolver = TrustedDocumentResolver(store, workspace, tenant_ids=allowed_tenants)

            def factory(job):
                client = QwenVisionClient(case.runtime.client.config,
                    transport=case.transport_by_owner.get(job.actor.owner_id, case.transport),
                                           dispatch_boundary=dispatcher)
                with dispatcher.ledger._connection() as connection:
                    billing = connection.execute("SELECT revision FROM billing_scopes WHERE scope_id=?",
                        (job.binding.billing_scope_id,)).fetchone()[0]
                    quotas = tuple((scope, connection.execute(
                        "SELECT revision FROM quota_scopes WHERE scope_id=?", (scope,)).fetchone()[0])
                        for scope in job.binding.quota_scope_ids)
                return DurableQwenVisionAdapter(client, dispatcher=dispatcher,
                    dispatch_binding=DispatchBinding(job.run, job.binding, billing, quotas, job.config.pricing),
                    quota_registry=QwenVisionQuotaRegistry(), requests_per_minute=job.config.requests_per_minute,
                    tokens_per_minute=job.config.tokens_per_minute, input_token_upper_bound=100,
                    pricing_profile_id="synthetic-b2", user_context=job.execution.user_context)

            limits = WorkerLimits(workers=workers, http=http or workers,
                resident_budget_bytes=(memory_pages or workers) * 128 * 1024 * 1024,
                claim_timeout_s=claim_timeout)
            scheduler = BoundedFairScheduler(dispatcher, store, resolver, factory, limits=limits,
                                              offline_testing=offline, renderer=renderer)
            case.schedulers.append(scheduler)
            return scheduler

        case.open_scheduler = open_scheduler
        case.scheduler = open_scheduler()
        return case

    yield create
    for case in reversed(cases):
        for scheduler in reversed(case.schedulers):
            if not scheduler._closed:
                result = asyncio.run(scheduler.shutdown(grace_s=5))
                assert result["drained"], scheduler.diagnostics()
            scheduler.dispatcher.close()
            scheduler.dispatcher.ledger.close()
        case.ledger.close()


def rows(case, table):
    with sqlite3.connect(case.ledger.path) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute("SELECT * FROM " + table)]


def add_queue_jobs(case, count, *, page_states=None, alternate_scope_at=None):
    """Create schema-v2 queue rows for queue-selection tests; no dispatch data is read."""
    from averon_import.services.ai_first.durable_job_store import _PAGE_NAMESPACE

    with case.ledger._connection() as connection:
        connection.row_factory = sqlite3.Row
        source_job = dict(connection.execute("SELECT * FROM durable_jobs LIMIT 1").fetchone())
        source_run = dict(connection.execute("SELECT * FROM runs WHERE run_id=?", (source_job["run_id"],)).fetchone())
        source_snapshot = dict(connection.execute(
            "SELECT * FROM durable_job_snapshots WHERE snapshot_id=?", (source_job["snapshot_id"],)).fetchone())
    created = []
    with case.ledger._connection() as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        for index in range(count):
            tenant, owner = source_job["tenant_id"], f"user-{index:04d}"
            document_id, run_id, snapshot_id = uuid4().hex, uuid4().hex, uuid4().hex
            job_id = "dj_" + uuid4().hex
            run_payload = json.loads(source_snapshot["run_json"])
            run_payload.update(run_id=run_id, tenant_id=tenant, document_id=document_id, generation=1)
            run_json = canonical(run_payload)
            binding = json.loads(source_snapshot["binding_json"])
            alternate_indices = ({alternate_scope_at} if type(alternate_scope_at) is int
                                 else set(alternate_scope_at or ()))
            if index in alternate_indices:
                binding["quota_scope_ids"] = ["quota_other"]
            binding_json = canonical(binding)
            connection.execute("INSERT INTO documents VALUES(?,?,1,?)", (tenant, document_id, run_id))
            connection.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?)", (
                run_id, tenant, document_id, 1, source_run["budget_units"],
                source_run["request_cap"], run_json))
            connection.execute("INSERT INTO durable_job_snapshots VALUES(?,?,?,?,?,?,?,?,?,?)", (
                snapshot_id, run_id, 1, source_snapshot["binding_id"], source_snapshot["binding_revision"],
                run_json, source_snapshot["config_json"], binding_json,
                source_snapshot["pricing_digest"], source_snapshot["snapshot_digest"]))
            connection.execute(
                "INSERT INTO durable_jobs(job_id,tenant_id,owner_id,document_id,run_id,generation,snapshot_id,"
                "request_digest,execution_id,execution_digest,execution_path_version,execution_bytes,execution_state,"
                "state,revision,cancel_revision,authorized_owner_epoch,last_document_turn,created_at,updated_at,finished_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,1,?,'ready','queued',1,0,?,0,?,?,NULL)",
                (job_id, tenant, owner, document_id, run_id, 1, snapshot_id, source_job["request_digest"],
                 source_job["execution_id"], source_job["execution_digest"], source_job["execution_bytes"],
                 source_job["authorized_owner_epoch"], source_job["created_at"], source_job["updated_at"]))
            page_state = page_states[index] if page_states is not None else "queued"
            candidate_id = uuid5(_PAGE_NAMESPACE, f"{run_id}:1:1").hex
            connection.execute("INSERT INTO durable_job_pages(job_id,run_id,page_number,candidate_attempt_id,"
                "attempt_id,state,claim_seq,owner_epoch,revision,result_bytes,safe_code)"
                " VALUES(?,?,1,?,NULL,?,0,NULL,1,0,NULL)", (job_id, run_id, candidate_id, page_state))
            created.append((job_id, tenant, owner, document_id))
        connection.commit()
    actor_template = case.jobs[0][1]
    return [(job_id, replace(actor_template, tenant_id=tenant, owner_id=owner, document_id=document_id,
                             generation=1))
            for job_id, tenant, owner, document_id in created]


async def wait_until(predicate, timeout=5):
    expires = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < expires, "test event timeout"
        await asyncio.sleep(0.005)


@pytest.mark.parametrize("parallel", [2, 4])
def test_real_gate_pool_allows_two_and_four_fake_posts(build, parallel):
    barrier = threading.Barrier(parallel)
    def response(page, *_args):
        barrier.wait(timeout=10)
        return _response(page)
    transport = FakeTransport(response)
    case = build(workers=parallel, pages=parallel, transport=transport)
    result = asyncio.run(case.scheduler.run_until_idle())
    assert transport.max_active == parallel
    assert len(transport.calls) == parallel
    assert all(row["state"] == "terminal" for row in rows(case, "attempts"))
    assert all(row["state"] == "completed" for row in rows(case, "durable_job_pages"))
    assert result["counts"]["peak_rendering"] == 1
    assert result["counts"]["active_pages"] == result["counts"]["resident_bytes"] == 0
    assert result["counts"]["peak_active_pages"] == parallel
    assert case.scheduler.dispatcher._calls == 0
    assert not case.scheduler.dispatcher._clients


def test_actual_renderer_is_one_process_and_serial(build, monkeypatch):
    from averon_import.services.ai_first import pdf_render_worker, orchestration
    case = build(workers=4, renderer=None)
    monkeypatch.setattr(orchestration.FitZPageRenderer, "render",
                        lambda *_args: (_ for _ in ()).throw(AssertionError("render in app process")))
    result = asyncio.run(case.scheduler.run_until_idle())
    assert len(case.transport.calls) == 4
    assert result["counts"]["peak_rendering"] == 1
    assert pdf_render_worker._get_pool()._max_workers == 1
    assert len(pdf_render_worker._get_pool()._processes) == 1


def test_live_clamp_ignores_parallel_worker_configuration(build):
    case = build(workers=4, offline=False)
    result = asyncio.run(case.scheduler.run_until_idle())
    assert result["admission"] == result["send_width"] == 1
    assert case.transport.max_active == 1
    assert result["counts"]["peak_active_pages"] == 1


def test_memory_limit_bounds_admission_and_retains_no_results(build):
    case = build(workers=4, memory_pages=2, transport=FakeTransport(delay_s=0.05))
    result = asyncio.run(case.scheduler.run_until_idle())
    assert result["admission"] == 2
    assert result["counts"]["peak_active_pages"] == 2
    assert result["counts"]["peak_resident_bytes"] <= case.scheduler.limits.resident_budget_bytes
    assert result["counts"]["resident_bytes"] == 0
    assert not case.scheduler._active
    assert case.scheduler.dispatcher._calls == 0


def test_persisted_two_level_round_robin_and_restart(build):
    case = build(owners=("a", "a", "b"), workers=1, pages=3)
    first = asyncio.run(case.scheduler.run_until_idle(max_claims=4))
    claims = [event for event in first["events"] if event[0] == "claim"]
    assert all(left[2] != right[2] for left, right in zip(claims, claims[1:]))
    a_jobs = [event[3] for event in claims if event[2] == "a"]
    assert len(a_jobs) == 2 and a_jobs[0] != a_jobs[1]
    turns = {row["owner_id"]: row["last_turn"] for row in rows(case, "durable_scheduler_users")}
    asyncio.run(case.scheduler.shutdown())
    case.scheduler.dispatcher.close()
    for receipt, actor in case.jobs:
        job = next(row for row in rows(case, "durable_jobs") if row["job_id"] == receipt.job_id)
        if job["state"] == "paused_restart":
            case.backend.resume(actor, receipt.job_id, uuid4().hex, job["revision"])
    next_scheduler = case.open_scheduler()
    next_result = asyncio.run(next_scheduler.run_until_idle(max_claims=1))
    next_claim = next(event for event in next_result["events"] if event[0] == "claim")
    assert next_claim[2] == min(turns, key=turns.get)
    assert next_result["turn"] == first["turn"] + 1
    sent = [(event[3], event[4]) for event in claims] + [(next_claim[3], next_claim[4])]
    assert len(sent) == len(set(sent))


def test_rpm_tpm_and_scope_concurrency_are_enforced_at_real_starts(build):
    case = build(pages=5, workers=4, quota={"requests": 2, "tokens": 400,
                 "concurrency": 2, "window_ms": 200})
    result = asyncio.run(case.scheduler.run_until_idle(wait_for_quota=True, max_wait_s=3))
    assert len(case.transport.calls) == 5
    assert case.transport.max_active <= 2
    for started in case.transport.started_at:
        assert sum(started <= item < started + 0.199 for item in case.transport.started_at) <= 2
    assert all(row["input_tokens"] + row["output_tokens"] == 200 for row in rows(case, "attempts"))
    assert result["pages"] == {"completed": 5}


@pytest.mark.parametrize("budget_scope", ["billing", "run"])
def test_temporary_b1_budget_hold_defers_then_rechecks_after_release(build, budget_scope):
    first_entered, release_first = threading.Event(), threading.Event()
    second_entered, release_second = threading.Event(), threading.Event()
    def response(page, *_args):
        if page == 1:
            first_entered.set()
            assert release_first.wait(10)
        else:
            second_entered.set()
            assert release_second.wait(10)
        return _response(page)
    case = build(pages=2, workers=2,
                 ceiling="0.35" if budget_scope == "billing" else None,
                 run_budget="0.35" if budget_scope == "run" else None,
                 transport=FakeTransport(response),
                 quota={"requests": 100, "window_ms": 100})
    async def scenario():
        running = asyncio.create_task(case.scheduler.run_until_idle(wait_for_quota=True, max_wait_s=3))
        await wait_until(first_entered.is_set)
        await wait_until(lambda: case.scheduler.metrics.snapshot()["counts"].get("budget_deferrals", 0) == 1)
        page_states = {row["page_number"]: row["state"] for row in rows(case, "durable_job_pages")}
        assert page_states == {1: "send_committed", 2: "queued"}
        assert len(rows(case, "attempts")) == 1
        assert len(case.transport.calls) == 1
        if budget_scope == "billing":
            billing = case.scheduler.dispatcher.ledger.snapshot()["billing"]["billing"]
            assert billing["held_units"] == rub_units("0.2")
            assert billing["spent_units"] + billing["held_units"] <= rub_units("0.35")
        else:
            run_id = rows(case, "durable_jobs")[0]["run_id"]
            with case.ledger._connection() as connection:
                spent, held = case.ledger._liability(connection, "run_id", run_id)
            assert held == rub_units("0.2") and spent + held <= rub_units("0.35")
        release_first.set()
        await wait_until(second_entered.is_set)
        by_page = {row["page_number"]: row for row in rows(case, "attempts")}
        first, second = by_page[1], by_page[2]
        assert first["state"] == "terminal" and first["actual_units"] < first["reserve_units"]
        assert second["state"] == "intent" and second["actual_units"] is None
        assert first["actual_units"] + second["reserve_units"] <= rub_units("0.35")
        release_second.set()
        await running
    asyncio.run(scenario())
    attempts = rows(case, "attempts")
    assert len(case.transport.calls) == len(attempts) == 2
    assert case.scheduler.metrics.snapshot()["counts"]["budget_deferrals"] == 1
    assert case.transport.started_pages == [1, 2]
    assert all(row["state"] == "terminal" for row in attempts)
    assert rows(case, "durable_jobs")[0]["state"] == "completed"
    if budget_scope == "billing":
        billing = case.scheduler.dispatcher.ledger.snapshot()["billing"]["billing"]
        assert billing["spent_units"] + billing["held_units"] <= rub_units("0.35")
    else:
        run_id = rows(case, "durable_jobs")[0]["run_id"]
        with case.ledger._connection() as connection:
            spent, held = case.ledger._liability(connection, "run_id", run_id)
        assert spent + held <= rub_units("0.35")


@pytest.mark.parametrize("budget_scope", ["billing", "run"])
def test_definitive_b1_budget_exhaustion_still_blocks_without_post(build, budget_scope):
    case = build(pages=1, workers=1,
                 ceiling="0.1" if budget_scope == "billing" else None,
                 run_budget="0.1" if budget_scope == "run" else None)
    asyncio.run(case.scheduler.run_until_idle())
    assert case.transport.calls == []
    assert rows(case, "attempts") == []
    assert rows(case, "durable_jobs")[0]["state"] == "blocked"
    assert rows(case, "durable_job_pages")[0]["state"] == "blocked"


def test_quota_deferral_releases_claim_and_does_not_retry_a_paid_attempt(build, monkeypatch):
    case = build(pages=1, workers=1)
    ledger = case.scheduler.dispatcher.ledger
    original = ledger.reserve_job_managed
    first = True
    def defer(*args, **kwargs):
        nonlocal first
        if first:
            first = False
            raise DeferredWithoutIntent("quota_exhausted")
        return original(*args, **kwargs)
    monkeypatch.setattr(ledger, "reserve_job_managed", defer)
    asyncio.run(case.scheduler.run_until_idle(max_claims=1))
    assert rows(case, "durable_job_pages")[0]["state"] == "quota_wait"
    assert rows(case, "attempts") == [] and case.transport.calls == []
    asyncio.run(case.scheduler.run_until_idle(wait_for_quota=True, max_wait_s=1))
    assert len(case.transport.calls) == len(rows(case, "attempts")) == 1
    assert not case.scheduler.dispatcher._failed.is_set()


def test_actual_start_spacing_survives_delayed_gate(build, monkeypatch):
    case = build(workers=4, pages=4, quota={"requests": 4, "window_ms": 240})
    ledger = case.scheduler.dispatcher.ledger
    original = ledger.commit_job_send_gate
    lock, calls = threading.Lock(), 0
    def delayed(*args, **kwargs):
        nonlocal calls
        with lock:
            calls += 1
            first = calls == 1
        # Delay only the first admitted request: an admission-based limiter
        # would let later requests overtake it and bunch around its POST.
        if first:
            time.sleep(0.2)
        return original(*args, **kwargs)
    monkeypatch.setattr(ledger, "commit_job_send_gate", delayed)
    asyncio.run(case.scheduler.run_until_idle())
    assert len(case.transport.calls) == 4
    assert all(right - left >= 0.055 for left, right in
               zip(case.transport.started_at, case.transport.started_at[1:]))


def test_cancel_before_reserve_has_no_attempt_or_post(build):
    entered, release = asyncio.Event(), asyncio.Event()
    async def render(*args):
        entered.set()
        await release.wait()
        return await fake_render(*args)
    case = build(pages=1, workers=1, renderer=render)
    async def scenario():
        running = asyncio.create_task(case.scheduler.run_until_idle())
        await entered.wait()
        receipt, actor = case.jobs[0]
        job = rows(case, "durable_jobs")[0]
        case.backend.cancel(actor, receipt.job_id, uuid4().hex, job["revision"])
        release.set()
        await running
    asyncio.run(scenario())
    assert not case.transport.calls and not rows(case, "attempts")
    assert rows(case, "durable_job_pages")[0]["state"] == "cancelled"


def test_cancel_after_gate_drains_authorized_post(build):
    entered, release = threading.Event(), threading.Event()
    def response(page, *_args):
        entered.set()
        assert release.wait(5)
        return _response(page)
    case = build(pages=2, workers=1, transport=FakeTransport(response))
    async def scenario():
        running = asyncio.create_task(case.scheduler.run_until_idle())
        await wait_until(entered.is_set)
        assert rows(case, "durable_job_pages")[0]["state"] == "send_committed"
        receipt, actor = case.jobs[0]
        case.backend.cancel(actor, receipt.job_id, uuid4().hex, rows(case, "durable_jobs")[0]["revision"])
        release.set()
        await running
    asyncio.run(scenario())
    assert len(case.transport.calls) == 1
    assert rows(case, "attempts")[0]["state"] == "terminal"
    assert rows(case, "durable_jobs")[0]["state"] == "cancelled"


def test_pause_and_claim_deadline_release_only_the_own_free_claim(build):
    async def slow(*args):
        await asyncio.sleep(0.06)
        return await fake_render(*args)
    case = build(pages=1, workers=1, renderer=slow, claim_timeout=0.03)
    asyncio.run(case.scheduler.run_until_idle(max_claims=1))
    assert rows(case, "durable_job_pages")[0]["state"] == "queued"
    assert not rows(case, "attempts") and not case.transport.calls
    asyncio.run(case.scheduler.pause(case.jobs[0][0].job_id))
    assert rows(case, "durable_jobs")[0]["state"] == "paused_restart"


@pytest.mark.parametrize("crash", ["timeout", "after_publication", "gate_uncertain"])
def test_restart_never_reposts_unknown_or_crashed_attempt(build, monkeypatch, crash):
    def timeout(*_args):
        raise TimeoutError("synthetic timeout")
    case = build(pages=1, workers=1, transport=FakeTransport(timeout) if crash == "timeout" else None)
    ledger = case.scheduler.dispatcher.ledger
    if crash == "after_publication":
        monkeypatch.setattr(ledger, "record_job_outcome", lambda *_a, **_k:
                            (_ for _ in ()).throw(CoordinationError("synthetic_crash")))
    elif crash == "gate_uncertain":
        monkeypatch.setattr(ledger, "commit_job_send_gate", lambda *_a, **_k:
                            (_ for _ in ()).throw(CommitReceiptUncertain("synthetic_gate_crash")))
    if crash == "timeout":
        asyncio.run(case.scheduler.run_until_idle())
    else:
        with pytest.raises(CoordinationError):
            asyncio.run(case.scheduler.run_until_idle())
    count = len(case.transport.calls)
    asyncio.run(case.scheduler.shutdown())
    case.scheduler.dispatcher.close()
    next_scheduler = case.open_scheduler()
    asyncio.run(next_scheduler.run_until_idle())
    assert len(case.transport.calls) == count
    assert rows(case, "attempts")[0]["state"] == {
        "timeout": "unknown", "after_publication": "terminal", "gate_uncertain": "not_sent"}[crash]
    assert all(row["state"] != "claimed" for row in rows(case, "durable_job_pages"))


def test_shutdown_deadline_retains_live_transport_ownership_and_slots(build):
    entered, release = threading.Event(), threading.Event()
    def response(page, *_args):
        entered.set()
        assert release.wait(5)
        return _response(page)
    case = build(pages=2, workers=1, transport=FakeTransport(response))
    async def scenario():
        running = asyncio.create_task(case.scheduler.run_until_idle())
        await wait_until(entered.is_set)
        result = await case.scheduler.shutdown(grace_s=0.02)
        assert not result["drained"] and result["outstanding"] == 1
        assert case.scheduler.metrics.snapshot()["counts"]["active_pages"] == 1
        assert case.scheduler.dispatcher._calls == 1
        release.set()
        await running
        assert (await case.scheduler.shutdown())["drained"]
    asyncio.run(scenario())
    assert len(case.transport.calls) == 1
    assert case.scheduler.metrics.snapshot()["counts"]["active_pages"] == 0
    assert rows(case, "durable_jobs")[0]["state"] == "paused_restart"


def test_stale_claim_release_and_same_epoch_reclaim_are_rejected(build):
    case = build(pages=1, workers=1)
    queue = case.scheduler.queue
    candidate = queue.candidates()[0]
    claim = queue.claim(candidate, case.jobs[0][1])
    assert not queue.candidates()
    assert queue.release(claim)
    newer = queue.claim(queue.candidates()[0], case.jobs[0][1])
    assert not queue.release(claim)
    assert queue.release(newer)
    assert not rows(case, "attempts")


def test_resolver_acl_source_and_route_import_boundaries(build):
    from pathlib import Path
    case = build(pages=1, workers=1)
    resolver = case.scheduler.resolver
    receipt, actor = case.jobs[0]
    asyncio.run(resolver.resolve_job(job_id=receipt.job_id))
    asyncio.run(resolver.resolve_job(job_id=receipt.job_id))
    assert resolver.full_inspections == 1
    AIWorkspaceStore(actor.source_path.parent).write("access.json", {
        "version": 1, "owner_id": "foreign", "legacy_reviewer_ids": []})
    with pytest.raises(CoordinationError, match="document_authorization_mismatch"):
        asyncio.run(resolver.resolve_job(job_id=receipt.job_id))
    main = Path(__file__).parents[1] / "averon_import" / "main.py"
    assert "document_resolver" not in main.read_text(encoding="utf-8")
    assert "BoundedFairScheduler" not in main.read_text(encoding="utf-8")


def test_b1_global_capacity_and_per_user_inflight_cap_are_independent(build):
    transport = FakeTransport(request_barrier=threading.Barrier(2))
    case = build(owners=("a", "b"), pages=2, workers=4, b1_capacity=2, transport=transport)
    result = asyncio.run(case.scheduler.run_until_idle())
    assert result["admission"] == 4 and result["send_width"] == 2
    assert transport.max_active == 2
    claims = [event for event in result["events"] if event[0] == "claim"]
    assert claims[0][2] != claims[1][2]
    assert all(row["state"] == "terminal" for row in rows(case, "attempts"))


def test_exhausted_quota_user_does_not_block_independent_user(build):
    case = build(owners=("a", "b"), pages=2, workers=2, isolated_scopes=True,
                 quota={"requests": 1, "window_ms": 60000})
    a, b = FakeTransport(), FakeTransport()
    case.transport_by_owner.update(a=a, b=b)
    asyncio.run(case.scheduler.run_until_idle())
    assert len(a.calls) == 1 and len(b.calls) == 2
    a_job, b_job = case.jobs[0][0].job_id, case.jobs[1][0].job_id
    states = {row["job_id"]: row["state"] for row in rows(case, "durable_jobs")}
    assert states[b_job] == "completed" and states[a_job] == "running"
    assert all(row["state"] != "claimed" for row in rows(case, "durable_job_pages"))


def test_scope_retry_after_filter_scans_past_first_64_candidates(build):
    owners = tuple(f"a{index:03d}" for index in range(66)) + ("b",)

    def retry_after(page, *_args):
        return replace(_response(page, status=429), headers={"Retry-After": "60"})

    scope_a_transport, scope_b_transport = FakeTransport(retry_after), FakeTransport()
    case = build(owners=owners, pages=1, workers=1, isolated_scopes=True)
    case.transport_by_owner.update({owner: scope_a_transport for owner in owners[:-1]})
    case.transport_by_owner["b"] = scope_b_transport

    first = asyncio.run(case.scheduler.run_until_idle(max_claims=1))
    assert scope_a_transport.started_pages == [1]
    assert scope_b_transport.calls == []
    assert case.scheduler._backoff[("scope", "quota")] > time.monotonic()
    assert first["counts"]["terminal"] == 1

    second = asyncio.run(case.scheduler.run_until_idle(max_claims=1))
    assert len(scope_a_transport.calls) == 1
    assert len(scope_b_transport.calls) == 1
    assert scope_b_transport.started_pages == [1]
    assert second["counts"]["claims"] == 2

    jobs = rows(case, "durable_jobs")
    run_a = next(row["run_id"] for row in jobs if row["owner_id"] == "a000")
    run_b = next(row["run_id"] for row in jobs if row["owner_id"] == "b")
    attempts = rows(case, "attempts")
    assert {row["run_id"] for row in attempts} == {run_a, run_b}
    assert len(attempts) == 2
    assert sum(row["state"] == "completed" for row in rows(case, "durable_job_pages")) == 1


def test_unknown_blocks_only_its_scopes_while_other_scope_progresses(build):
    case = build(owners=("a", "b"), pages=2, workers=2, isolated_scopes=True)
    def timeout(*_args):
        raise TimeoutError("synthetic unknown")
    a, b = FakeTransport(timeout), FakeTransport()
    case.transport_by_owner.update(a=a, b=b)
    asyncio.run(case.scheduler.run_until_idle())
    assert len(a.calls) == 1 and len(b.calls) == 2
    billings = {row["scope_id"]: row["blocked"] for row in rows(case, "billing_scopes")}
    assert billings == {"billing": 1, "billing_other": 0}
    assert not case.scheduler.dispatcher._failed.is_set()


def test_429_backoff_reduces_send_width_and_never_retries_that_page(build):
    case = build(pages=2, workers=4)
    def limited(page, *_args):
        response = _response(page, status=429)
        return replace(response, headers={"Retry-After": "0.1"})
    case.transport.handler = limited
    result = asyncio.run(case.scheduler.run_until_idle(max_claims=1))
    assert result["adaptive_send_width"] == 3
    assert len(case.transport.calls) == 1
    assert rows(case, "attempts")[0]["state"] == "terminal"
    asyncio.run(case.scheduler.run_until_idle())
    assert len(case.transport.calls) == 1  # Scope is still in its local backoff.
    case.transport.handler = None
    asyncio.run(case.scheduler.run_until_idle(wait_for_quota=True, max_wait_s=2))
    assert case.transport.started_pages == [1, 2]


def test_page_and_http_semaphores_are_reusable_after_renderer_failure(build):
    from averon_import.services.ai_first.dispatch import PAGE_CAPACITY
    from averon_import.services.ai_first.qwen_vision_adapter import _HTTP_CAPACITY
    def fail(*_args):
        raise RuntimeError("synthetic renderer failure")
    async def render(*args):
        if args[1] == 1:
            fail()
        return await fake_render(*args)
    case = build(pages=2, workers=2, renderer=render)
    result = asyncio.run(case.scheduler.run_until_idle())
    assert result["pages"] == {"completed": 1, "failed": 1}
    for capacity in (PAGE_CAPACITY, _HTTP_CAPACITY):
        acquired = 0
        try:
            while capacity.try_acquire():
                acquired += 1
            assert acquired == capacity.limit
        finally:
            for _ in range(acquired):
                capacity.release()
    assert case.scheduler.dispatcher._calls == 0


def test_no_claim_without_global_page_slot(build):
    from averon_import.services.ai_first.dispatch import PAGE_CAPACITY
    case = build(pages=1, workers=1)
    assert all(PAGE_CAPACITY.try_acquire() for _ in range(PAGE_CAPACITY.limit))
    try:
        result = asyncio.run(case.scheduler.run_until_idle())
        assert result["turn"] == 0
        assert rows(case, "durable_job_pages")[0]["state"] == "queued"
    finally:
        for _ in range(PAGE_CAPACITY.limit):
            PAGE_CAPACITY.release()
    asyncio.run(case.scheduler.run_until_idle())
    assert len(case.transport.calls) == 1


def test_bounded_busy_retry_does_not_fail_page_or_dispatcher(build, monkeypatch):
    case = build(pages=1, workers=1)
    original = case.scheduler.queue.candidates
    calls = 0
    def busy(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise CoordinationError("ledger_busy")
        return original(*args, **kwargs)
    monkeypatch.setattr(case.scheduler.queue, "candidates", busy)
    result = asyncio.run(case.scheduler.run_until_idle())
    assert result["counts"]["busy"] == 2
    assert len(case.transport.calls) == 1
    assert not case.scheduler.dispatcher._failed.is_set()


def test_cancelling_scheduler_task_drains_post_without_releasing_its_slots(build):
    entered, release = threading.Event(), threading.Event()
    def response(page, *_args):
        entered.set()
        assert release.wait(5)
        return _response(page)
    case = build(pages=1, workers=1, transport=FakeTransport(response))
    async def scenario():
        task = asyncio.create_task(case.scheduler.run_until_idle())
        await wait_until(entered.is_set)
        task.cancel()
        await asyncio.sleep(0.02)
        assert case.scheduler.metrics.snapshot()["counts"]["active_pages"] == 1
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await case.scheduler.shutdown())["drained"]
    asyncio.run(scenario())
    assert len(case.transport.calls) == 1
    assert rows(case, "attempts")[0]["state"] == "terminal"


def test_fake_parallel_mode_rejects_https_transport_before_claim(build):
    from averon_import.services.ocr.qwen_vision_client import _HttpsTransport
    case = build(pages=1, workers=4, transport=_HttpsTransport())
    with pytest.raises(CoordinationError, match="scheduler_fake_transport_required"):
        asyncio.run(case.scheduler.run_until_idle())
    assert not rows(case, "attempts")
    assert rows(case, "durable_job_pages")[0]["state"] == "queued"
    assert not case.scheduler.dispatcher._clients


def test_scheduler_page_selection_uses_index_seeks_with_large_page_queue(build):
    from uuid import uuid5, UUID
    case = build(pages=1, workers=1)
    job_id = case.jobs[0][0].job_id
    with sqlite3.connect(case.ledger.path) as connection:
        run_id = connection.execute("SELECT run_id FROM durable_jobs WHERE job_id=?", (job_id,)).fetchone()[0]
        # Queue-query load fixture only: no source/dispatch path consumes these
        # extra rows. All rows obey schema-v2 identity and state constraints.
        connection.executemany(
            "INSERT INTO durable_job_pages(job_id,run_id,page_number,candidate_attempt_id,state,claim_seq,revision,result_bytes)"
            " VALUES(?,?,?,?,'queued',0,1,0)",
            [(job_id, run_id, page, uuid5(UUID(run_id), str(page)).hex) for page in range(2, 20001)])
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT p.page_number FROM durable_job_pages p INDEXED BY durable_ready_pages"
            " WHERE p.state=? AND p.job_id=? AND p.attempt_id IS NULL"
            " AND NOT EXISTS(SELECT 1 FROM attempts a WHERE a.run_id=p.run_id AND a.page_number=p.page_number)"
            " ORDER BY p.page_number LIMIT 1", ("queued", job_id)).fetchall()
    assert any("SEARCH p USING INDEX durable_ready_pages" in row[3] for row in plan), plan
    assert not any("SCAN p" in row[3] for row in plan), plan
    assert case.scheduler.queue.candidates()[0].page_number == 1


def test_scheduler_scans_past_257_jobs_without_pages_and_quota_capacity(build, monkeypatch):
    case = build(pages=1, workers=1, isolated_scopes=True,
                 quota={"requests": 1, "window_ms": 60000})
    asyncio.run(case.scheduler.run_until_idle())  # Persist one request against the shared quota.
    page_states = ["failed"] * 128 + ["queued"] * 132
    jobs = add_queue_jobs(case, 260, page_states=page_states, alternate_scope_at={258, 259})
    with case.ledger._connection() as connection:
        connection.execute("UPDATE durable_jobs SET state='paused_restart' WHERE job_id=?", (jobs[256][0],))
        connection.execute("UPDATE durable_jobs SET state='blocked' WHERE job_id=?", (jobs[257][0],))
        connection.execute("UPDATE durable_jobs SET authorized_owner_epoch=? WHERE job_id=?",
            (case.scheduler.dispatcher._owner.epoch + 1, jobs[258][0]))
    batch_sizes = []
    original_batch = case.scheduler.queue._candidate_batch

    def track_batch(connection, cursor):
        batch = original_batch(connection, cursor)
        batch_sizes.append(len(batch))
        assert len(batch) <= 64
        return batch

    monkeypatch.setattr(case.scheduler.queue, "_candidate_batch", track_batch)
    candidates = case.scheduler.queue.candidates(limit=4)
    assert [candidate.job_id for candidate in candidates] == [jobs[-1][0]]
    assert batch_sizes == [64, 64, 64, 64, 1]
    persisted = {row["job_id"]: row for row in rows(case, "durable_jobs")}
    assert all(persisted[job_id]["state"] == "queued" for job_id, _actor in jobs[:256])
    assert persisted[jobs[256][0]]["state"] == "paused_restart"
    assert persisted[jobs[257][0]]["state"] == "blocked"
    assert persisted[jobs[258][0]]["authorized_owner_epoch"] == case.scheduler.dispatcher._owner.epoch + 1
    assert persisted[jobs[259][0]]["state"] == "queued"
    pages = {row["job_id"]: row["state"] for row in rows(case, "durable_job_pages")}
    assert all(pages[job_id] == page_states[index] for index, (job_id, _actor) in enumerate(jobs))


def test_persisted_user_round_robin_reaches_jobs_after_first_256(build):
    case = build(pages=1, workers=1)
    jobs = add_queue_jobs(case, 257)
    skipped = {case.jobs[0][0].job_id}
    selected = []
    for _ in range(3):
        candidate = case.scheduler.queue.candidates(skipped, limit=8)[0]
        actor = next(actor for job_id, actor in jobs if job_id == candidate.job_id)
        claim = case.scheduler.queue.claim(candidate, actor, skipped)
        assert claim is not None
        selected.append(candidate.owner_id)
        assert case.scheduler.queue.release(claim)
    assert selected == ["user-0000", "user-0001", "user-0002"]


def test_claim_and_persisted_fairness_are_one_rollback_boundary(build, monkeypatch):
    case = build(pages=1, workers=1)
    queue = case.scheduler.queue
    candidate = queue.candidates()[0]
    before = rows(case, "durable_job_pages"), rows(case, "durable_jobs")
    original = case.scheduler.store._claim_page_for_dispatch
    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise CoordinationError("synthetic_claim_crash")
    monkeypatch.setattr(case.scheduler.store, "_claim_page_for_dispatch", interrupted)
    with pytest.raises(CoordinationError, match="synthetic_claim_crash"):
        queue.claim(candidate, case.jobs[0][1])
    assert before == (rows(case, "durable_job_pages"), rows(case, "durable_jobs"))
    assert rows(case, "durable_scheduler_users") == []
    assert rows(case, "durable_scheduler_state")[0]["turn_seq"] == 0


def test_cancel_between_selection_and_claim_does_not_spend_a_turn(build):
    case = build(owners=("a", "b"), pages=1, workers=1)
    queue = case.scheduler.queue
    candidate = queue.candidates()[0]
    receipt, actor = next((receipt, actor) for receipt, actor in case.jobs if receipt.job_id == candidate.job_id)
    job = next(job for job in rows(case, "durable_jobs") if job["job_id"] == receipt.job_id)
    case.backend.cancel(actor, receipt.job_id, uuid4().hex, job["revision"])
    assert queue.claim(candidate, actor) is None
    assert rows(case, "durable_scheduler_state")[0]["turn_seq"] == 0
    asyncio.run(case.scheduler.run_until_idle())
    assert len(case.transport.calls) == 1


def test_bad_source_does_not_head_of_line_block_verified_document(build):
    case = build(owners=("a", "b"), pages=1, workers=1)
    first = case.scheduler.queue.candidates()[0]
    _receipt, actor = next((r, a) for r, a in case.jobs if r.job_id == first.job_id)
    actor.source_path.write_bytes(b"damaged PDF")
    result = asyncio.run(case.scheduler.run_until_idle())
    assert result["jobs"] == {"blocked": 1, "completed": 1}
    assert len(case.transport.calls) == 1
    assert result["counts"]["blocked_inputs"] == 1


def test_page_memory_preflight_and_pinned_prompt_fail_before_claim(build):
    case = build(pages=1, workers=1)
    original = case.scheduler.adapter_factory
    def mismatched(job):
        adapter = original(job)
        adapter._user_context = "different private context"
        return adapter
    case.scheduler.adapter_factory = mismatched
    with pytest.raises(CoordinationError, match="scheduler_snapshot_mismatch"):
        asyncio.run(case.scheduler.run_until_idle())
    assert not rows(case, "attempts") and not case.transport.calls
    assert rows(case, "durable_job_pages")[0]["state"] == "queued"
    assert case.scheduler.dispatcher._calls == 0
    assert not case.scheduler.dispatcher._clients


def test_memory_bound_rejects_oversized_adapter_before_claim(build):
    case = build(pages=1, workers=1)
    case.scheduler.pool.limits = replace(case.scheduler.pool.limits, peak_page_bytes=1)
    with pytest.raises(CoordinationError, match="scheduler_page_memory_bound"):
        asyncio.run(case.scheduler.run_until_idle())
    assert not rows(case, "attempts") and not case.transport.calls
    assert case.scheduler.metrics.snapshot()["counts"].get("claims", 0) == 0


def test_unapproved_tenant_is_skipped_without_projection_changes(build):
    case = build(owners=("a", "b"), tenants=("tenant", "foreign"), pages=1, workers=1)
    foreign_id = case.jobs[1][0].job_id
    before = next(row for row in rows(case, "durable_jobs") if row["job_id"] == foreign_id)
    asyncio.run(case.scheduler.run_until_idle())
    asyncio.run(case.scheduler.shutdown())
    assert before == next(row for row in rows(case, "durable_jobs") if row["job_id"] == foreign_id)
    assert len(case.transport.calls) == 1
    assert next(row for row in rows(case, "durable_job_pages") if row["job_id"] == foreign_id)["state"] == "queued"


def test_explicit_tenant_allowlist_keeps_tenant_owner_fairness(build):
    case = build(owners=("same", "same"), tenants=("tenant", "foreign"),
                 allowed_tenants=("tenant", "foreign"), pages=2, workers=1)
    result = asyncio.run(case.scheduler.run_until_idle())
    claims = [event for event in result["events"] if event[0] == "claim"]
    assert len(case.transport.calls) == 4
    assert all(left[1] != right[1] for left, right in zip(claims, claims[1:]))


def test_serve_stop_signal_stops_admission_inside_a_running_batch(build):
    entered, release, stop = threading.Event(), threading.Event(), threading.Event()
    def response(page, *_args):
        entered.set()
        assert release.wait(5)
        return _response(page)
    case = build(pages=2, workers=1, transport=FakeTransport(response))
    async def scenario():
        serving = asyncio.create_task(case.scheduler.serve(stop))
        await wait_until(entered.is_set)
        stop.set()
        await wait_until(case.scheduler.stopping.is_set)
        release.set()
        await serving
        assert (await case.scheduler.shutdown())["drained"]
    asyncio.run(scenario())
    assert len(case.transport.calls) == 1
    assert rows(case, "durable_jobs")[0]["state"] == "paused_restart"
