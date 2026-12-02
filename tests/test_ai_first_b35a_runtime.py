"""B3.5a runtime composition tests: real schema-v2/B1, fake provider only."""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Request

from averon_import.services.ai_first.coordination_contracts import (
    CoordinationError, Binding,
)
from averon_import.services.ai_first.durable_dispatch import credential_tag, target_digest
from averon_import.services.ai_first.durable_dispatch import DurableDispatcher
from averon_import.services.ai_first.document_resolver import TrustedDocumentResolver
from averon_import.services.ai_first.durable_runtime import DurableAIFirstRuntime
from averon_import.services.ai_first.local_workflow import AIWorkspaceStore
from averon_import.services.ai_first.page_worker_pool import WorkerLimits
from averon_import.services.ai_first.private_acl import secure_private_path
from averon_import.services.ai_first.qwen_vision_adapter import QwenVisionQuotaRegistry
from averon_import.services.ai_first.review import (
    confirm_page_complete, new_review_state, record_row_decision,
    record_row_role_classification, resolve_review_issue,
)
from averon_import.services.secrets import MemorySecretStore
from averon_import.services.workspace import WorkspaceService
from b32_test_support import close_case, make_case
from test_ai_first_b34a_final_closure import closure_offline_mode
from test_ai_first_durable_dispatch import image
from test_ai_first_qwen_vision_adapter import FakeTransport, _response


pytestmark = pytest.mark.usefixtures("closure_offline_mode")


_LIVE_ENV = {
    "AVERON_AI_DURABLE_DISPATCH": "1",
    "AVERON_AI_FIRST_RPM_LIMIT": "100",
    "AVERON_AI_FIRST_TPM_LIMIT": "100000",
    "AVERON_AI_FIRST_INPUT_TOKEN_UPPER_BOUND": "256",
    "AVERON_AI_FIRST_MAX_REQUESTS": "100",
    "AVERON_AI_FIRST_MAX_BUDGET_RUB": "50",
    "AVERON_AI_FIRST_INPUT_RUB_PER_1K": "1",
    "AVERON_AI_FIRST_OUTPUT_RUB_PER_1K": "1",
    "AVERON_AI_FIRST_MAX_OUTPUT_TOKENS": "128",
    "AVERON_AI_FIRST_DPI": "72",
    "AVERON_AI_FIRST_REQUEST_TIMEOUT_S": "2",
    "AVERON_YANDEX_AI_API_KEY": "synthetic-runtime-key",
}


async def _render(_path, page, _dpi, _config):
    return image(page)


def _publish(_document_id, store, report, progress, projection=None):
    old_draft = store.read("transcription.json")
    old_review = store.read("review.json")
    if old_draft is None or old_review is None:
        review = new_review_state(report.draft)
    else:
        from averon_import.services.ai_first.contracts import AIDocumentDraft, AIReviewState
        from averon_import.services.ai_first.review import reconcile_reprocessed_pages
        import json
        review = reconcile_reprocessed_pages(
            AIDocumentDraft.model_validate(old_draft),
            report.draft,
            AIReviewState.model_validate_json(json.dumps(old_review, ensure_ascii=False)),
        )
    report_data = report.model_dump(
        mode="json", exclude={"draft": True, "pages": {"__all__": {"extraction"}}})
    if projection is not None:
        report_data["durable_projection"] = projection
    store.write_many({
        "transcription.json": report.draft.model_dump(mode="json"),
        "review.json": review.model_dump(mode="json"),
        "report.json": report_data,
        "progress.json": progress,
    })


def _prepare(tmp_path, *, pages=1, transport=None, renderer=None, limits=None, reviewers=()):
    case = make_case(tmp_path / "case", pages=pages)
    workspace_service = WorkspaceService(case.root / "runtime-workspace")
    workspace = workspace_service.create(case.pdf, {
        "page_count": pages,
        "uploaded_by_user_id": "runtime-owner",
    })
    secure_private_path(workspace.pdf_path, directory=False)
    AIWorkspaceStore(workspace.root).write("access.json", {
        "version": 1, "owner_id": "runtime-owner", "legacy_reviewer_ids": list(reviewers),
    })
    settings = SimpleNamespace(
        folder_id="synthetic-project",
        llm_model="qwen3.6-35b-a3b",
        llm_base_url="https://ai.api.cloud.yandex.net/v1",
    )
    env = {
        **_LIVE_ENV,
        "AVERON_AI_DURABLE_LEDGER_ROOT": str(case.root / "ledger"),
        "AVERON_AI_DURABLE_EVIDENCE_ROOT": str(case.root / "evidence"),
        "AVERON_AI_DURABLE_EXECUTION_ROOT": str(case.root / "private-document-storage"),
        "AVERON_AI_DURABLE_INSTALLATION_ID": case.installation_id,
        "AVERON_AI_DURABLE_TENANT_ID": "tenant",
        "AVERON_AI_DURABLE_MAINTENANCE_ROOT": str(case.control),
    }
    secret_store = MemorySecretStore()
    from averon_import.services.ai_first.local_workflow import build_live_qwen_runtime
    probe, _config = build_live_qwen_runtime(
        settings=settings, secret_store=secret_store,
        quota_registry=QwenVisionQuotaRegistry(), user_context="synthetic test",
        page_count=pages, environ=env,
    )
    binding = Binding(
        "runtime_binding", 1, "runtime_credential_generation",
        credential_tag(probe.client.config, "runtime_credential_generation"),
        "billing", ("quota",), target_digest(probe.client.config),
    )
    with case.ledger.dispatcher_for_jobs() as owner:
        case.ledger.put_binding(owner, uuid4().hex, binding)
    runtime_args = {
        "workspace_service": workspace_service,
        "settings_supplier": lambda: settings,
        "secret_store": secret_store,
        "document_lease": lambda document_id: lambda: None,
        "is_admin": lambda _tenant, _owner: False,
        "on_report": _publish,
        "environ": env,
        "offline_testing": True,
        "renderer": renderer,
        "transport": transport or FakeTransport(),
        "limits": limits or WorkerLimits(),
    }
    return case, workspace, runtime_args, env


async def _open(args):
    return await DurableAIFirstRuntime.open(**args)


async def _wait_terminal(runtime, job_id, owner="runtime-owner", timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        public = runtime.public_job(job_id, owner)
        if public["status"] in {"completed", "cancelled", "failed"}:
            return public
        await asyncio.sleep(0.01)
    raise AssertionError(runtime.diagnostics() if hasattr(runtime, "diagnostics") else
                         runtime.scheduler.diagnostics())


def test_pdf_to_durable_fake_post_projection_review_and_xlsx_admission(tmp_path):
    from averon_import.services.ai_first.contracts import AIDocumentDraft, AIReviewState
    from averon_import.services.ai_first.pilot_export import (
        build_ai_first_pilot_xlsx, preview_ai_first_pilot_export,
    )

    case, workspace, args, _env = _prepare(tmp_path, pages=1, reviewers=("legacy-reviewer",))

    async def exercise():
        runtime = await _open(args)
        try:
            submitted = await runtime.submit(
                workspace, owner_id="runtime-owner", pages=(1,), user_context="synthetic test")
            result = await _wait_terminal(runtime, submitted["id"])
            assert result["status"] == "completed", {
                "job": result, "scheduler": runtime.scheduler.diagnostics(),
                "publication_failures": runtime._publication_failures,
            }
            assert len(args["transport"].calls) == 1
            store = AIWorkspaceStore(workspace.root)
            raw_report = store.read("report.json")
            draft = AIDocumentDraft.model_validate(store.read("transcription.json"))
            review = AIReviewState.model_validate_json(
                __import__("json").dumps(store.read("review.json"), ensure_ascii=False))
            assert raw_report["run_id"]
            assert raw_report["pages"][0]["state"] == "completed"
            assert len(raw_report["pages"][0]["attempts"]) == 1
            assert raw_report["pages"][0]["attempts"][0]["request_started"] is True
            assert draft.pages[0].raw_model_payload
            assert store.read("progress.json") == {"1": "completed"}
            assert runtime.progress(workspace.document_id, "legacy-reviewer") == {"1": "completed"}
            row = draft.pages[0].tables[0].rows[0]
            review = record_row_decision(
                draft, review, row.id, disposition="confirmed", reviewer_id="legacy-reviewer")
            review = record_row_role_classification(
                draft, review, row.id, role="standalone_item", reviewer_id="legacy-reviewer")
            review = confirm_page_complete(draft, review, 1, reviewer_id="legacy-reviewer")
            for issue in draft.issues:
                if issue.severity in {"review", "blocking"}:
                    review = resolve_review_issue(
                        draft, review, issue.id, reviewer_id="legacy-reviewer",
                        detail="Checked against the synthetic source PDF.")
            store.write("review.json", review.model_dump(mode="json"))
            reopened = AIReviewState.model_validate_json(
                __import__("json").dumps(store.read("review.json"), ensure_ascii=False))
            assert reopened.decisions[row.id].reviewer_id == "legacy-reviewer"
            preview = preview_ai_first_pilot_export(
                draft, reopened, raw_report, page_numbers=(1,), document_name="synthetic.pdf")
            assert preview["page_numbers"] == [1]
            workbook = build_ai_first_pilot_xlsx(
                draft, reopened, raw_report, page_numbers=(1,), document_name="synthetic.pdf")
            assert workbook.startswith(b"PK\x03\x04")
        finally:
            assert (await runtime.close(grace_s=5))["drained"]

    try:
        asyncio.run(exercise())
    finally:
        close_case(case)


@pytest.mark.parametrize("parallel", [2, 4])
def test_runtime_fake_http_parallelism_keeps_pdf_renderer_serial(tmp_path, parallel):
    barrier = threading.Barrier(parallel)
    transport = FakeTransport(request_barrier=barrier)
    limits = WorkerLimits(
        workers=parallel, http=parallel,
        resident_budget_bytes=parallel * 128 * 1024 * 1024,
    )
    case, workspace, args, _env = _prepare(
        tmp_path, pages=parallel, transport=transport, renderer=_render, limits=limits)

    async def exercise():
        runtime = await _open(args)
        try:
            submitted = await runtime.submit(
                workspace, owner_id="runtime-owner", pages=tuple(range(1, parallel + 1)),
                user_context="synthetic test")
            result = await _wait_terminal(runtime, submitted["id"], timeout=8)
            assert result["status"] == "completed"
            assert transport.max_active == parallel
            assert len(transport.calls) == parallel
            assert runtime.scheduler.diagnostics()["counts"]["peak_rendering"] == 1
        finally:
            assert (await runtime.close(grace_s=5))["drained"]

    try:
        asyncio.run(exercise())
    finally:
        close_case(case)


def test_resolver_rechecks_document_acl_and_tenant(tmp_path):
    case, workspace, args, _env = _prepare(tmp_path, pages=1, renderer=_render)

    async def exercise():
        runtime = await _open(args)
        runtime._stop.set()
        runtime.scheduler.stopping.set()
        try:
            submitted = await runtime.submit(
                workspace, owner_id="runtime-owner", pages=(1,), user_context="synthetic test")
            foreign = TrustedDocumentResolver(
                runtime.store, runtime.workspace_service, tenant_id="other-tenant")
            with pytest.raises(CoordinationError, match="document_authorization_mismatch"):
                await foreign.load_job(job_id=submitted["id"])

            AIWorkspaceStore(workspace.root).write("access.json", {
                "version": 1, "owner_id": "different-owner", "legacy_reviewer_ids": [],
            })
            with pytest.raises(CoordinationError, match="document_authorization_mismatch"):
                await runtime.resolver.load_job(job_id=submitted["id"])
            assert args["transport"].calls == []
        finally:
            assert (await runtime.close(grace_s=5))["drained"]

    try:
        asyncio.run(exercise())
    finally:
        close_case(case)


def test_runtime_live_composition_keeps_send_clamp_at_one(tmp_path):
    transport = FakeTransport(delay_s=0.04)
    limits = WorkerLimits(
        workers=4, http=4, resident_budget_bytes=4 * 128 * 1024 * 1024,
    )
    case, workspace, args, _env = _prepare(
        tmp_path, pages=4, transport=transport, renderer=_render, limits=limits)
    args["offline_testing"] = False

    async def exercise():
        runtime = await _open(args)
        try:
            submitted = await runtime.submit(
                workspace, owner_id="runtime-owner", pages=(1, 2, 3, 4),
                user_context="synthetic test")
            result = await _wait_terminal(runtime, submitted["id"], timeout=8)
            assert result["status"] == "completed"
            assert runtime.scheduler.diagnostics()["send_width"] == 1
            assert transport.max_active == 1
            assert len(transport.calls) == 4
        finally:
            assert (await runtime.close(grace_s=5))["drained"]

    try:
        asyncio.run(exercise())
    finally:
        close_case(case)


def test_restart_resumes_persisted_safe_job_and_preserves_owner_fence(tmp_path):
    case, workspace, args, _env = _prepare(tmp_path, pages=1, renderer=_render)
    transport = args["transport"]

    async def exercise():
        first = await _open(args)
        first._stop.set()
        first.scheduler.stopping.set()
        submitted = await first.submit(
            workspace, owner_id="runtime-owner", pages=(1,), user_context="synthetic test")
        assert await first.scheduler.pause(submitted["id"])
        assert (await first.close(grace_s=5))["drained"]
        second = await _open(args)
        try:
            result = await _wait_terminal(second, submitted["id"])
            assert result["status"] == "completed"
            assert len(transport.calls) == 1
            with pytest.raises(CoordinationError, match="durable_job_not_found"):
                second.public_job(submitted["id"], "another-owner")
        finally:
            assert (await second.close(grace_s=5))["drained"]

    try:
        asyncio.run(exercise())
    finally:
        close_case(case)


def test_r10_missing_terminal_evidence_republishes_page_failure_without_repost(tmp_path):
    from averon_import.services.ai_first.contracts import AIDocumentDraft, AIReviewState

    case, workspace, args, _env = _prepare(tmp_path, pages=2, renderer=_render)
    transport = args["transport"]
    from uuid import UUID, uuid5

    def run_receipts(connection, run_id):
        attempts = connection.execute(
            "SELECT attempt_id,operation_id FROM attempts WHERE run_id=? ORDER BY page_number",
            (run_id,)).fetchall()
        operation_ids = [row[1] for row in attempts]
        operation_ids.extend(uuid5(UUID(row[0]), "settlement").hex for row in attempts)
        placeholders = ",".join("?" for _ in operation_ids)
        return tuple(tuple(row) for row in connection.execute(
            f"SELECT * FROM operations WHERE operation_id IN ({placeholders}) ORDER BY operation_id",
            operation_ids))

    async def exercise():
        first = await _open(args)
        submitted = await first.submit(
            workspace, owner_id="runtime-owner", pages=(1, 2), user_context="synthetic test")
        assert (await _wait_terminal(first, submitted["id"], timeout=8))["status"] == "completed"
        store = AIWorkspaceStore(workspace.root)
        initial = store.read("report.json")
        assert [page["state"] for page in initial["pages"]] == ["completed", "completed"]
        first_draft = AIDocumentDraft.model_validate(store.read("transcription.json"))
        assert first_draft.pages[1].tables[0].rows
        row = first_draft.pages[1].tables[0].rows[0]
        review = AIReviewState.model_validate_json(
            __import__("json").dumps(store.read("review.json"), ensure_ascii=False))
        review = record_row_decision(
            first_draft, review, row.id, disposition="confirmed", reviewer_id="legacy-reviewer")
        store.write("review.json", review.model_dump(mode="json"))

        resolved = await first.resolver.load_job(job_id=submitted["id"])
        history = await asyncio.to_thread(
            first.dispatcher.ledger.checkpoint_attempts, first.dispatcher._owner, resolved.run)
        missing_attempt = next(item["attempt_id"] for item in history if item["page_number"] == 1)
        missing_path = first.dispatcher.evidence.path(missing_attempt)
        with first.dispatcher.ledger._connection() as connection:
            initial_attempt = connection.execute(
                "SELECT attempt_id,state,reserve_units,actual_units,evidence_digest FROM attempts"
                " WHERE attempt_id=?", (missing_attempt,)).fetchone()
            initial_page = connection.execute(
                "SELECT state,safe_code,attempt_id FROM durable_job_pages"
                " WHERE job_id=? AND page_number=1", (submitted["id"],)).fetchone()
            initial_job = connection.execute(
                "SELECT state,revision,finished_at FROM durable_jobs WHERE job_id=?",
                (submitted["id"],)).fetchone()
            attempts_before = connection.execute(
                "SELECT attempt_id,state,reserve_units,actual_units FROM attempts"
                " WHERE run_id=? ORDER BY page_number", (resolved.run.run_id,)).fetchall()
            receipts_before = run_receipts(connection, resolved.run.run_id)
        assert initial_attempt[1] == "terminal"
        assert tuple(initial_page) == ("completed", None, missing_attempt)
        assert initial_job[0] == "completed"
        missing_path.unlink()
        assert (await first.close(grace_s=5))["drained"]

        second = await _open(args)
        # Keep the diagnostics snapshot ahead of terminal publication.
        second._stop.set()
        second.scheduler.stopping.set()
        try:
            recovery = second.dispatcher.startup["recovery"]
            assert submitted["id"] in recovery.repaired
            assert submitted["id"] not in recovery.settled
            assert not any(job_id == submitted["id"] for job_id, _code in recovery.quarantined)
            status, pages = await second._all_status(resolved.actor, submitted["id"])
            page_one = next(page for page in pages if page.page_number == 1)
            assert status.state == "completed_with_errors"
            assert (page_one.state, page_one.safe_code) == ("failed", "evidence_missing")
            public_status = second.store.get_status(resolved.actor, submitted["id"])
            assert public_status.pages[0].safe_code == "evidence_missing"
            with second.dispatcher.ledger._connection() as connection:
                recovered_attempt = connection.execute(
                    "SELECT attempt_id,state,reserve_units,actual_units,evidence_digest FROM attempts"
                    " WHERE attempt_id=?", (missing_attempt,)).fetchone()
                recovered_page = connection.execute(
                    "SELECT state,safe_code,attempt_id FROM durable_job_pages"
                    " WHERE job_id=? AND page_number=1", (submitted["id"],)).fetchone()
                recovered_job = connection.execute(
                    "SELECT state,revision,finished_at FROM durable_jobs WHERE job_id=?",
                    (submitted["id"],)).fetchone()
            assert tuple(recovered_attempt) == tuple(initial_attempt)
            assert tuple(recovered_page) == ("failed", "evidence_missing", missing_attempt)
            assert recovered_job[0] == "completed_with_errors"
            assert recovered_job[2] == initial_job[2]
            await second._publish_job(submitted["id"])
            report = store.read("report.json")
            assert report["pages"][0]["state"] == "failed"
            assert report["pages"][0]["attempts"][0]["safe_error_code"] == "evidence_missing"
            assert report["pages"][1]["state"] == "completed"
            draft = AIDocumentDraft.model_validate(store.read("transcription.json"))
            assert draft.pages[0].status == "failed"
            assert draft.pages[1].raw_model_payload == first_draft.pages[1].raw_model_payload
            updated_review = AIReviewState.model_validate_json(
                __import__("json").dumps(store.read("review.json"), ensure_ascii=False))
            assert updated_review.decisions[row.id].active
            assert updated_review.decisions[row.id].reviewer_id == "legacy-reviewer"
            with second.dispatcher.ledger._connection() as connection:
                attempts_after = connection.execute(
                    "SELECT attempt_id,state,reserve_units,actual_units FROM attempts"
                    " WHERE run_id=? ORDER BY page_number", (resolved.run.run_id,)).fetchall()
                receipts_after = run_receipts(connection, resolved.run.run_id)
            assert [tuple(item) for item in attempts_after] == [tuple(item) for item in attempts_before]
            assert receipts_after == receipts_before
            assert len(transport.calls) == 2
        finally:
            assert (await second.close(grace_s=5))["drained"]

    try:
        asyncio.run(exercise())
    finally:
        close_case(case)


def test_projection_republication_tracks_blocked_and_late_terminal_state_without_rewriting_unchanged(tmp_path):
    from averon_import.services.ai_first.contracts import AIDocumentDraft, AIReviewState

    case, workspace, args, _env = _prepare(tmp_path, pages=2, renderer=_render)

    async def exercise():
        runtime = await _open(args)
        try:
            submitted = await runtime.submit(
                workspace, owner_id="runtime-owner", pages=(1, 2), user_context="synthetic test")
            assert (await _wait_terminal(runtime, submitted["id"], timeout=8))["status"] == "completed"
            store = AIWorkspaceStore(workspace.root)
            await runtime._publish_job(submitted["id"])
            runtime._stop.set()
            runtime.scheduler.stopping.set()
            await asyncio.sleep(0)
            names = ("report.json", "transcription.json", "review.json", "progress.json")
            before = {name: (store.root / name).read_bytes() for name in names}
            mtimes = {name: (store.root / name).stat().st_mtime_ns for name in names}
            await runtime._publish_job(submitted["id"])
            assert {name: (store.root / name).read_bytes() for name in names} == before
            assert {name: (store.root / name).stat().st_mtime_ns for name in names} == mtimes

            report = store.read("report.json")
            draft = AIDocumentDraft.model_validate(store.read("transcription.json"))
            review = AIReviewState.model_validate_json(
                __import__("json").dumps(store.read("review.json"), ensure_ascii=False))
            row = draft.pages[1].tables[0].rows[0]
            review = record_row_decision(
                draft, review, row.id, disposition="confirmed", reviewer_id="runtime-owner")
            store.write("review.json", review.model_dump(mode="json"))

            with runtime.store.ledger._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "UPDATE durable_job_pages SET state='failed',safe_code='late_result_pending',"
                    "revision=revision+1 WHERE job_id=? AND page_number=1", (submitted["id"],))
                connection.execute(
                    "UPDATE durable_jobs SET state='blocked',revision=revision+1"
                    " WHERE job_id=?", (submitted["id"],))
                connection.commit()
            await runtime._publish_job(submitted["id"])
            blocked = store.read("report.json")
            assert blocked["status"] == "completed_with_errors"
            assert blocked["pages"][0]["state"] == "failed"
            assert blocked["pages"][1]["state"] == "completed"
            current_review = AIReviewState.model_validate_json(
                __import__("json").dumps(store.read("review.json"), ensure_ascii=False))
            assert current_review.decisions[row.id].active
            assert current_review.decisions[row.id].reviewer_id == "runtime-owner"

            with runtime.store.ledger._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "UPDATE durable_job_pages SET state='completed',safe_code=NULL,"
                    "revision=revision+1 WHERE job_id=? AND page_number=1", (submitted["id"],))
                connection.execute(
                    "UPDATE durable_jobs SET state='completed',revision=revision+1"
                    " WHERE job_id=?", (submitted["id"],))
                connection.commit()
            await runtime._publish_job(submitted["id"])
            late = store.read("report.json")
            assert late["status"] == "completed"
            assert late["pages"][0]["state"] == "completed"
            assert late["pages"][1]["state"] == "completed"
            latest_review = AIReviewState.model_validate_json(
                __import__("json").dumps(store.read("review.json"), ensure_ascii=False))
            assert latest_review.decisions[row.id].active
            assert latest_review.decisions[row.id].reviewer_id == "runtime-owner"
            assert len(late["pages"][0]["attempts"]) == 1
        finally:
            assert (await runtime.close(grace_s=5))["drained"]

    try:
        asyncio.run(exercise())
    finally:
        close_case(case)


def test_registration_rolls_back_with_failed_t0_and_select_run_failure_keeps_accepted_job(tmp_path, monkeypatch):
    case, workspace, args, _env = _prepare(tmp_path, pages=1, renderer=_render)

    async def exercise():
        runtime = await _open(args)
        try:
            first = await runtime.submit(
                workspace, owner_id="runtime-owner", pages=(1,), user_context="synthetic test")
            assert (await _wait_terminal(runtime, first["id"], timeout=8))["status"] == "completed"
            with runtime.store.ledger._connection() as connection:
                before = connection.execute(
                    "SELECT generation,active_run_id FROM documents WHERE tenant_id=? AND document_id=?",
                    ("tenant", workspace.document_id)).fetchone()
                runs_before = connection.execute(
                    "SELECT COUNT(*) FROM runs WHERE tenant_id=? AND document_id=?",
                    ("tenant", workspace.document_id)).fetchone()[0]
                jobs_before = connection.execute(
                    "SELECT COUNT(*) FROM durable_jobs WHERE tenant_id=? AND document_id=?",
                    ("tenant", workspace.document_id)).fetchone()[0]
            original_fault = runtime.store._fault

            def fail_t0(label):
                if label == "before_t0_commit":
                    raise RuntimeError("synthetic T0 interruption")
                return original_fault(label)

            runtime.store._fault = fail_t0
            with pytest.raises(RuntimeError, match="synthetic T0 interruption"):
                await runtime.submit(workspace, owner_id="runtime-owner", pages=(1,),
                                     user_context="synthetic retry", start_new_run=True)
            runtime.store._fault = original_fault
            with runtime.store.ledger._connection() as connection:
                after = connection.execute(
                    "SELECT generation,active_run_id FROM documents WHERE tenant_id=? AND document_id=?",
                    ("tenant", workspace.document_id)).fetchone()
                runs_after = connection.execute(
                    "SELECT COUNT(*) FROM runs WHERE tenant_id=? AND document_id=?",
                    ("tenant", workspace.document_id)).fetchone()[0]
                jobs_after = connection.execute(
                    "SELECT COUNT(*) FROM durable_jobs WHERE tenant_id=? AND document_id=?",
                    ("tenant", workspace.document_id)).fetchone()[0]
            assert tuple(after) == tuple(before)
            assert runs_after == runs_before
            assert jobs_after == jobs_before

            from averon_import.services.ai_first.local_workflow import AIWorkspaceStore as WorkspaceStore

            def fail_select(*_args, **_kwargs):
                raise RuntimeError("synthetic active-run projection failure")

            monkeypatch.setattr(WorkspaceStore, "select_run", fail_select)
            accepted = await runtime.submit(
                workspace, owner_id="runtime-owner", pages=(1,), user_context="synthetic accepted",
                start_new_run=True)
            assert accepted["status"] == "queued"
            assert "принят" in accepted["message"]
            assert runtime._owned_status(accepted["id"], "runtime-owner")["job_id"] == accepted["id"]
            assert (await _wait_terminal(runtime, accepted["id"], timeout=8))["status"] == "completed"
        finally:
            assert (await runtime.close(grace_s=5))["drained"]

    try:
        asyncio.run(exercise())
    finally:
        close_case(case)


def test_unexpected_scheduler_exit_fails_closed_and_retains_owner_fence(tmp_path):
    case, workspace, args, _env = _prepare(tmp_path, pages=1, renderer=_render)

    async def exercise():
        runtime = await _open(args)

        async def fail_scheduler():
            raise RuntimeError("synthetic scheduler failure")

        runtime.scheduler.run_until_idle = fail_scheduler
        try:
            deadline = time.monotonic() + 3
            while runtime._fatal is None and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert runtime._fatal == "durable_scheduler_failed"
            assert runtime.scheduler.stopping.is_set()
            with pytest.raises(CoordinationError, match="durable_runtime_unavailable"):
                await runtime.submit(workspace, owner_id="runtime-owner", pages=(1,),
                                     user_context="synthetic test")
            with pytest.raises(CoordinationError, match="dispatcher_busy"):
                await DurableDispatcher.open(
                    args["environ"]["AVERON_AI_DURABLE_LEDGER_ROOT"],
                    installation_id=args["environ"]["AVERON_AI_DURABLE_INSTALLATION_ID"],
                    evidence_root=args["environ"]["AVERON_AI_DURABLE_EVIDENCE_ROOT"],
                    enabled=True, job_managed=True, schema_version=2,
                    maintenance_root=args["environ"]["AVERON_AI_DURABLE_MAINTENANCE_ROOT"],
                )
            assert args["transport"].calls == []
        finally:
            assert (await runtime.close(grace_s=5))["drained"]

    try:
        asyncio.run(exercise())
    finally:
        close_case(case)


def test_fastapi_lifespan_durable_pdf_review_xlsx_acl_cancel_offline(tmp_path, monkeypatch):
    """Exercise the existing API with its real lifespan and a network-denying fake transport."""
    import json
    import socket
    from urllib.parse import urlsplit

    from averon_import import main
    from averon_import.services.auth import CurrentUser, Role
    from averon_import.services.ocr.qwen_vision_client import _HttpsTransport
    from averon_import.services.workspace import WorkspaceService

    render_started = threading.Event()
    release_second_render = threading.Event()
    render_lock = threading.Lock()
    render_calls = 0

    async def renderer(path, page, dpi, config):
        nonlocal render_calls
        with render_lock:
            render_calls += 1
            call_number = render_calls
        if call_number == 2:
            render_started.set()
            if not await asyncio.to_thread(release_second_render.wait, 8):
                raise AssertionError("test did not release the held second render")
        return await _render(path, page, dpi, config)

    transport = FakeTransport()
    case, _initial_workspace, runtime_args, environ = _prepare(
        tmp_path, pages=1, transport=transport, renderer=renderer,
    )
    settings = runtime_args["settings_supplier"]()
    api_workspace_service = WorkspaceService(case.root / "api-workspaces")
    for key, value in {
        **environ,
        "AVERON_DATA_DIR": str(case.root / "api-data"),
        "AVERON_AI_FIRST_UI_ENABLED": "1",
        "AVERON_AI_FIRST_LIVE_ENABLED": "1",
        "AVERON_AI_FIRST_DURABLE_RUNTIME": "1",
        "AVERON_AI_DURABLE_DISPATCH": "1",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(main, "workspace_service", api_workspace_service)
    monkeypatch.setattr(main, "app_settings_service", SimpleNamespace(
        settings=SimpleNamespace(yandex=settings), warnings_snapshot=lambda: [],
    ))
    monkeypatch.setattr(main, "secret_store", runtime_args["secret_store"])
    monkeypatch.setattr(main, "AI_FIRST_UI_ENABLED", True)
    monkeypatch.setattr(main, "AI_FIRST_LIVE_ENABLED", True)
    monkeypatch.setattr(main, "AI_FIRST_FAKE_OCR_ENABLED", False)
    monkeypatch.setattr(main, "_durable_owner_is_admin", lambda _tenant, _owner: False)

    original_open = DurableAIFirstRuntime.open

    async def open_with_fake_transport(**kwargs):
        return await original_open(
            **kwargs, offline_testing=True, renderer=renderer, transport=transport,
            limits=WorkerLimits(),
        )

    monkeypatch.setattr(
        DurableAIFirstRuntime,
        "open",
        classmethod(lambda _cls, **kwargs: open_with_fake_transport(**kwargs)),
    )

    outbound_attempts = []

    def forbid_outbound(*_args, **_kwargs):
        outbound_attempts.append(True)
        raise AssertionError("offline durable API test attempted outbound HTTP")

    monkeypatch.setattr(_HttpsTransport, "post", forbid_outbound)
    monkeypatch.setattr(socket, "create_connection", forbid_outbound)

    previous_overrides = dict(main.app.dependency_overrides)

    def authenticated(request: Request):
        identity = request.headers.get("x-test-user-id", "runtime-owner")
        role = Role.ADMIN if request.headers.get("x-test-admin") == "1" else Role.USER
        return CurrentUser(username=identity, role=role, user_id=identity)

    main.app.dependency_overrides[main.require_authenticated] = authenticated

    class LifespanASGIClient:
        def __init__(self, application):
            self.application = application
            self.loop = asyncio.new_event_loop()
            self.started = threading.Event()
            self.stop_event = None
            self.errors = []
            self.thread = threading.Thread(target=self._run, daemon=True)

        def _run(self):
            asyncio.set_event_loop(self.loop)

            async def serve():
                self.stop_event = asyncio.Event()
                async with self.application.router.lifespan_context(self.application):
                    self.started.set()
                    await self.stop_event.wait()

            try:
                self.loop.run_until_complete(serve())
            except BaseException as exc:
                self.errors.append(exc)
                self.started.set()
            finally:
                self.loop.run_until_complete(self.loop.shutdown_asyncgens())
                self.loop.close()

        def start(self):
            self.thread.start()
            assert self.started.wait(15), "FastAPI lifespan did not start"
            if self.errors:
                raise self.errors[0]

        def request(self, method, target, *, body=b"", headers=()):
            parsed = urlsplit(target)
            response_messages = []
            sent = False

            async def receive():
                nonlocal sent
                if sent:
                    return {"type": "http.disconnect"}
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}

            async def send(message):
                response_messages.append(message)

            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": method, "scheme": "http", "path": parsed.path,
                "raw_path": parsed.path.encode(), "query_string": parsed.query.encode(),
                "headers": [(b"host", b"offline.test"), *headers],
                "client": ("127.0.0.1", 12345), "server": ("offline.test", 80),
            }

            async def invoke():
                await self.application(scope, receive, send)

            future = asyncio.run_coroutine_threadsafe(invoke(), self.loop)
            future.result(timeout=15)
            status = next(item["status"] for item in response_messages
                          if item["type"] == "http.response.start")
            content = b"".join(item.get("body", b"") for item in response_messages
                                if item["type"] == "http.response.body")
            return SimpleNamespace(status_code=status, content=content,
                                   json=lambda: json.loads(content or b"{}"))

        def json(self, method, target, payload=None, *, user="runtime-owner", admin=False):
            headers = [
                (b"content-type", b"application/json"),
                (b"x-test-user-id", user.encode()),
            ]
            if admin:
                headers.append((b"x-test-admin", b"1"))
            return self.request(method, target,
                                body=json.dumps(payload or {}).encode(), headers=headers)

        def close(self):
            if self.thread.is_alive() and self.stop_event is not None:
                self.loop.call_soon_threadsafe(self.stop_event.set)
                self.thread.join(timeout=35)
            assert not self.thread.is_alive(), "FastAPI lifespan did not shut down"
            if self.errors:
                raise self.errors[0]

    client = LifespanASGIClient(main.app)
    runtime = None
    try:
        client.start()
        health_user = client.json("GET", "/api/admin/health")
        assert health_user.status_code == 403
        health_admin = client.json("GET", "/api/admin/health", admin=True)
        assert health_admin.status_code == 200
        runtime_status = health_admin.json()["durable_ai_first"]
        assert runtime_status == {
            "enabled": True, "active": True, "scheduler_active": True,
            "admission_open": True, "fatal_code": None,
        }

        boundary = "averon-offline-upload-boundary"
        pdf_bytes = case.pdf.read_bytes()
        upload_body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"small.pdf\"\r\n"
            "Content-Type: application/pdf\r\n\r\n"
        ).encode() + pdf_bytes + f"\r\n--{boundary}--\r\n".encode()
        owner_headers = [
            (b"content-type", f"multipart/form-data; boundary={boundary}".encode()),
            (b"x-test-user-id", b"runtime-owner"),
        ]
        uploaded = client.request("POST", "/api/documents", body=upload_body,
                                  headers=owner_headers)
        assert uploaded.status_code == 200, uploaded.content
        document_id = uploaded.json()["document_id"]

        recognized = client.json("POST", f"/api/documents/{document_id}/ai-first/recognize", {
            "mode": "qwen", "pages": [1], "live_acknowledged": True,
            "user_context": "offline fake-transport integration",
        })
        assert recognized.status_code == 200, recognized.content
        job_id = recognized.json()["id"]
        assert job_id.startswith("dj_")

        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            job_response = client.json("GET", f"/api/jobs/{job_id}")
            assert job_response.status_code == 200, job_response.content
            job = job_response.json()
            if job["status"] in {"completed", "failed", "cancelled"}:
                break
            time.sleep(0.025)
        assert job["status"] == "completed", job
        progress = client.json("GET", f"/api/documents/{document_id}/ai-first/progress")
        assert progress.status_code == 200
        assert progress.json()["progress"] == {"1": "completed"}

        assert client.json("GET", f"/api/documents/{document_id}/ai-first",
                           user="other-user").status_code == 404
        assert client.json("GET", f"/api/jobs/{job_id}", user="other-user").status_code == 404

        base = f"/api/documents/{document_id}/ai-first"
        state = client.json("GET", base).json()
        row = state["draft"]["pages"][0]["tables"][0]["rows"][0]
        role = client.json("POST", f"{base}/review/row-role", {
            "record_id": row["id"], "role": "standalone_item",
        })
        assert role.status_code == 200, role.content
        decision = client.json("POST", f"{base}/review/row", {
            "record_id": row["id"], "disposition": "confirmed", "confirmed": True,
        })
        assert decision.status_code == 200, decision.content
        complete = client.json("POST", f"{base}/review/complete-page", {"page_number": 1})
        assert complete.status_code == 200, complete.content
        for issue in state["draft"].get("issues", []):
            if issue.get("severity") in {"review", "blocking"}:
                resolved = client.json("POST", f"{base}/review/resolve-issue", {
                    "issue_id": issue["id"], "detail": "Checked in offline integration test.",
                })
                assert resolved.status_code == 200, resolved.content
        preview = client.json("POST", f"{base}/pilot-export/preview", {"page_numbers": [1]})
        assert preview.status_code == 200, preview.content
        exported = client.json("POST", f"{base}/pilot-export", {"page_numbers": [1]})
        assert exported.status_code == 200 and exported.content.startswith(b"PK\x03\x04")

        second = client.json("POST", f"/api/documents/{document_id}/ai-first/recognize", {
            "mode": "qwen", "pages": [1], "start_new_run": True,
            "live_acknowledged": True,
        })
        assert second.status_code == 200, second.content
        second_job = second.json()["id"]
        assert render_started.wait(6), "second page never reached the held pre-gate render"
        cancelled = client.json("POST", f"/api/jobs/{second_job}/cancel")
        assert cancelled.status_code == 200, cancelled.content
        assert cancelled.json()["cancel_requested"] is True
        release_second_render.set()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            cancelled_job = client.json("GET", f"/api/jobs/{second_job}")
            assert cancelled_job.status_code == 200, cancelled_job.content
            if cancelled_job.json()["status"] in {"cancelled", "failed", "completed"}:
                break
            time.sleep(0.025)
        assert cancelled_job.json()["status"] == "cancelled", cancelled_job.content
        runtime = main.app.state.ai_first_durable_runtime
        assert len(transport.calls) == 1
        assert len(runtime.dispatcher.ledger.snapshot()["attempts"]) == 1
        assert outbound_attempts == []

        async def fail_scheduler():
            raise RuntimeError("synthetic operator-visibility fault")

        runtime.scheduler.run_until_idle = fail_scheduler
        deadline = time.monotonic() + 3
        fatal_health = None
        while time.monotonic() < deadline:
            fatal_health = client.json("GET", "/api/admin/health", admin=True).json()
            if fatal_health["durable_ai_first"]["fatal_code"] is not None:
                break
            time.sleep(0.025)
        assert fatal_health["durable_ai_first"] == {
            "enabled": True, "active": True, "scheduler_active": False,
            "admission_open": False, "fatal_code": "durable_scheduler_failed",
        }
    finally:
        release_second_render.set()
        client.close()
        main.app.dependency_overrides.clear()
        main.app.dependency_overrides.update(previous_overrides)
        close_case(case)
    assert runtime is not None and runtime._closed


def test_cancel_before_gate_sends_nothing_and_unknown_outcome_is_never_reposted(tmp_path):
    render_started = asyncio.Event()
    release_render = asyncio.Event()

    async def held_render(path, page, dpi, config):
        render_started.set()
        await release_render.wait()
        return await _render(path, page, dpi, config)

    case, workspace, args, _env = _prepare(tmp_path, pages=1, renderer=held_render)

    async def exercise():
        runtime = await _open(args)
        try:
            submitted = await runtime.submit(
                workspace, owner_id="runtime-owner", pages=(1,), user_context="synthetic test")
            await asyncio.wait_for(render_started.wait(), timeout=4)
            cancelling = asyncio.create_task(runtime.cancel(submitted["id"], "runtime-owner"))
            await asyncio.sleep(0.02)
            release_render.set()
            await cancelling
            result = await _wait_terminal(runtime, submitted["id"])
            assert result["status"] == "cancelled"
            assert args["transport"].calls == []
        finally:
            release_render.set()
            assert (await runtime.close(grace_s=5))["drained"]

    try:
        asyncio.run(exercise())
    finally:
        close_case(case)


def test_cancel_during_post_settles_once_and_shutdown_drains_worker(tmp_path):
    release_post = threading.Event()

    def delayed(page, _number, _kwargs):
        assert release_post.wait(4)
        return _response(page)

    transport = FakeTransport(handler=delayed)
    case, workspace, args, _env = _prepare(
        tmp_path, pages=1, transport=transport, renderer=_render)

    async def exercise():
        runtime = await _open(args)
        submitted = await runtime.submit(
            workspace, owner_id="runtime-owner", pages=(1,), user_context="synthetic test")
        assert await asyncio.to_thread(transport.started_event.wait, 4)
        cancel_task = asyncio.create_task(runtime.cancel(submitted["id"], "runtime-owner"))
        await asyncio.sleep(0.02)
        release_post.set()
        await cancel_task
        result = await _wait_terminal(runtime, submitted["id"])
        assert result["status"] in {"cancelled", "completed"}
        assert len(transport.calls) == 1
        assert (await runtime.close(grace_s=5))["drained"]

    try:
        asyncio.run(exercise())
    finally:
        release_post.set()
        close_case(case)


def test_shutdown_retains_owner_lease_until_active_post_settles(tmp_path):
    release_post = threading.Event()

    def delayed(page, _number, _kwargs):
        assert release_post.wait(4)
        return _response(page)

    transport = FakeTransport(handler=delayed)
    case, workspace, args, _env = _prepare(
        tmp_path, pages=1, transport=transport, renderer=_render)

    async def exercise():
        runtime = await _open(args)
        submitted = await runtime.submit(
            workspace, owner_id="runtime-owner", pages=(1,), user_context="synthetic test")
        assert await asyncio.to_thread(transport.started_event.wait, 4)
        first_close = await runtime.close(grace_s=0.02)
        assert not first_close["drained"] and first_close["outstanding"] == 1
        with pytest.raises(CoordinationError, match="dispatcher_busy"):
            await DurableDispatcher.open(
                args["environ"]["AVERON_AI_DURABLE_LEDGER_ROOT"],
                installation_id=args["environ"]["AVERON_AI_DURABLE_INSTALLATION_ID"],
                evidence_root=args["environ"]["AVERON_AI_DURABLE_EVIDENCE_ROOT"],
                enabled=True, job_managed=True, schema_version=2,
                maintenance_root=args["environ"]["AVERON_AI_DURABLE_MAINTENANCE_ROOT"],
            )
        release_post.set()
        await _wait_terminal(runtime, submitted["id"])
        assert (await runtime.close(grace_s=5))["drained"]
        assert len(transport.calls) == 1

    try:
        asyncio.run(exercise())
    finally:
        release_post.set()
        close_case(case)


def test_unknown_outcome_is_not_reposted_after_runtime_restart(tmp_path):
    def timeout(_page, _number, _kwargs):
        raise TimeoutError("synthetic uncertain response")

    transport = FakeTransport(handler=timeout)
    case, workspace, args, _env = _prepare(
        tmp_path, pages=1, transport=transport, renderer=_render)

    async def exercise():
        first = await _open(args)
        submitted = await first.submit(
            workspace, owner_id="runtime-owner", pages=(1,), user_context="synthetic test")
        result = await _wait_terminal(first, submitted["id"])
        assert result["status"] in {"failed", "completed"}
        assert len(transport.calls) == 1
        assert (await first.close(grace_s=5))["drained"]
        second = await _open(args)
        try:
            await asyncio.sleep(0.15)
            def durable_financial_state():
                with second.dispatcher.ledger._connection() as connection:
                    return {
                        "documents": tuple(tuple(row) for row in connection.execute(
                            "SELECT * FROM documents WHERE tenant_id=? AND document_id=?",
                            ("tenant", workspace.document_id))),
                        "runs": tuple(tuple(row) for row in connection.execute(
                            "SELECT * FROM runs WHERE tenant_id=? AND document_id=? ORDER BY run_id",
                            ("tenant", workspace.document_id))),
                        "jobs": tuple(tuple(row) for row in connection.execute(
                            "SELECT * FROM durable_jobs WHERE tenant_id=? AND document_id=? ORDER BY job_id",
                            ("tenant", workspace.document_id))),
                        "pages": tuple(tuple(row) for row in connection.execute(
                            "SELECT * FROM durable_job_pages WHERE job_id IN (SELECT job_id FROM durable_jobs"
                            " WHERE tenant_id=? AND document_id=?) ORDER BY job_id,page_number",
                            ("tenant", workspace.document_id))),
                        "attempts": tuple(tuple(row) for row in connection.execute(
                            "SELECT * FROM attempts WHERE run_id IN (SELECT run_id FROM runs"
                            " WHERE tenant_id=? AND document_id=?) ORDER BY attempt_id",
                            ("tenant", workspace.document_id))),
                        "quota_reservations": tuple(tuple(row) for row in connection.execute(
                            "SELECT * FROM attempt_quota_reservations WHERE attempt_id IN"
                            " (SELECT attempt_id FROM attempts WHERE run_id IN (SELECT run_id FROM runs"
                            " WHERE tenant_id=? AND document_id=?)) ORDER BY attempt_id,quota_scope_id",
                            ("tenant", workspace.document_id))),
                        "operations": tuple(tuple(row) for row in connection.execute(
                            "SELECT * FROM operations ORDER BY operation_id")),
                        "billing": tuple(tuple(row) for row in connection.execute(
                            "SELECT * FROM billing_scopes ORDER BY scope_id")),
                        "quotas": tuple(tuple(row) for row in connection.execute(
                            "SELECT * FROM quota_scopes ORDER BY scope_id")),
                    }

            before = durable_financial_state()
            assert len(before["jobs"]) == 1
            assert len(before["runs"]) == 1
            assert len(before["attempts"]) == 1
            assert before["attempts"][0][17] == "unknown"
            billing_scope_id = before["attempts"][0][9]
            assert any(row[0] == billing_scope_id and row[-1] == 1 for row in before["billing"])
            assert before["quota_reservations"]
            quota_scope_ids = {row[1] for row in before["quota_reservations"]}
            assert quota_scope_ids
            assert all(any(scope[0] == scope_id and scope[-1] == 1 for scope in before["quotas"])
                       for scope_id in quota_scope_ids)
            with pytest.raises(CoordinationError, match="needs_reconciliation"):
                await second.submit(
                    workspace, owner_id="runtime-owner", pages=(1,), user_context="synthetic test",
                    retry_pages=(1,),
                )
            assert durable_financial_state() == before
            assert len(transport.calls) == 1
        finally:
            assert (await second.close(grace_s=5))["drained"]

    try:
        asyncio.run(exercise())
    finally:
        close_case(case)


def test_default_app_lifespan_does_not_start_durable_runtime(monkeypatch, tmp_path):
    monkeypatch.delenv("AVERON_AI_FIRST_DURABLE_RUNTIME", raising=False)
    monkeypatch.setenv("AVERON_DATA_DIR", str(tmp_path / "app-data"))
    from averon_import import main

    async def exercise():
        async with main._ai_first_lifespan(main.app):
            assert main.app.state.ai_first_durable_runtime is None

    asyncio.run(exercise())


def test_explicit_internal_flag_builds_runtime_from_app_composition(monkeypatch):
    from averon_import import main
    from averon_import.services.ai_first.durable_runtime import DurableAIFirstRuntime

    captured = {}

    class RuntimeStub:
        async def close(self, *, grace_s):
            return {"drained": True, "outstanding": 0}

    async def open_stub(**kwargs):
        captured.update(kwargs)
        return RuntimeStub()

    monkeypatch.setenv("AVERON_AI_FIRST_DURABLE_RUNTIME", "1")
    monkeypatch.setenv("AVERON_AI_DURABLE_DISPATCH", "1")
    monkeypatch.setattr(main, "AI_FIRST_UI_ENABLED", True)
    monkeypatch.setattr(main, "AI_FIRST_LIVE_ENABLED", True)
    monkeypatch.setattr(DurableAIFirstRuntime, "open", staticmethod(open_stub))

    async def exercise():
        async with main._ai_first_lifespan(main.app):
            assert isinstance(main.app.state.ai_first_durable_runtime, RuntimeStub)

    asyncio.run(exercise())
    assert captured["workspace_service"] is main.workspace_service
    assert captured["secret_store"] is main.secret_store
    assert captured["document_lease"] == main.document_activity_registry.acquire
    assert "on_report" in captured and "settings_supplier" in captured
    assert captured["environ"]["AVERON_AI_DURABLE_DISPATCH"] == "1"
