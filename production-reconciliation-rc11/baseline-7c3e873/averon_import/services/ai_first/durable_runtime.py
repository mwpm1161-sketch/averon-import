"""Explicit B3.5a composition for the existing AI-first PDF workflow.

The runtime consumes a separately provisioned schema-v2 B1 ledger, evidence
root and execution root. It never bootstraps financial authority or performs a
provider request outside DurableDispatcher and BoundedFairScheduler.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import time
from uuid import UUID, uuid4, uuid5

from .coordination_contracts import CoordinationError, Binding, Run, fingerprint, identifier, rub_units
from .document_resolver import TrustedDocumentResolver
from .durable_dispatch import DispatchBinding, DurableDispatcher, credential_tag, target_digest, units_rub
from .durable_execution_store import PrivateExecutionStore
from .durable_job_contracts import (
    ExecutionProfile, FinancialSnapshotInput, PageSelection, SubmissionRequest,
)
from .durable_job_store import DurableJobStore
from .durable_qwen_adapter import DurableQwenVisionAdapter, configuration_digest
from .local_workflow import AIWorkspaceStore, build_live_qwen_runtime
from .orchestration import (
    AdapterDescriptor, OrchestrationReport, PageAttempt, PageRunRecord, TokenUsage,
)
from .page_worker_pool import WorkerLimits
from .qwen_vision_adapter import QwenVisionQuotaRegistry
from .scheduler import BoundedFairScheduler
from .assembly import assemble_document_draft, failed_page
from .pdf_render_worker import inspect_source_async, page_region_points_async
from .private_acl import _reject_reparse, verify_private_path
from averon_import.services.ocr.qwen_vision_client import QwenVisionClient, _PROMPT


_TERMINAL_JOB_STATES = ("completed", "completed_with_errors", "cancelled", "failed", "blocked")
_RESTART_ACTIVE_STATES = ("queued", "running", "paused_restart")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _elapsed_seconds(started: str, finished: str) -> float:
    try:
        start = datetime.fromisoformat(started.replace("Z", "+00:00"))
        end = datetime.fromisoformat(finished.replace("Z", "+00:00"))
        return max(0.0, (end - start).total_seconds())
    except (TypeError, ValueError):
        return 0.0


class DurableAIFirstRuntime:
    """Owns the schema-v2 lease, scheduler loop and their clients for one app lifespan."""

    def __init__(self, dispatcher, store, execution_store, resolver, scheduler, *,
                 tenant_id, workspace_service, settings_supplier, secret_store,
                 document_lease, is_admin, on_report, environ, transport=None):
        self.dispatcher, self.store = dispatcher, store
        self.execution_store, self.resolver, self.scheduler = execution_store, resolver, scheduler
        self.tenant_id, self.workspace_service = tenant_id, workspace_service
        self.settings_supplier, self.secret_store = settings_supplier, secret_store
        self.document_lease, self.is_admin, self.on_report = document_lease, is_admin, on_report
        self.environ, self.transport = dict(environ), transport
        self._stop = asyncio.Event()
        self._submit_lock = asyncio.Lock()
        self._serve_task = None
        self._closing = False
        self._closed = False
        self._fatal = None
        self._publication_failures: dict[str, str] = {}
        self._last_publication_scan = 0.0

    @classmethod
    async def open(cls, *, workspace_service, settings_supplier, secret_store,
                   document_lease, is_admin, on_report, environ=None,
                   offline_testing=False, renderer=None, transport=None,
                   limits=None):
        env = dict(os.environ if environ is None else environ)
        if env.get("AVERON_AI_DURABLE_DISPATCH") != "1":
            raise CoordinationError("durable_mode_required")
        required = {
            "ledger_root": "AVERON_AI_DURABLE_LEDGER_ROOT",
            "evidence_root": "AVERON_AI_DURABLE_EVIDENCE_ROOT",
            "execution_root": "AVERON_AI_DURABLE_EXECUTION_ROOT",
            "installation_id": "AVERON_AI_DURABLE_INSTALLATION_ID",
            "tenant_id": "AVERON_AI_DURABLE_TENANT_ID",
        }
        values = {key: env.get(name, "").strip() for key, name in required.items()}
        if any(not value for value in values.values()):
            raise CoordinationError("durable_runtime_configuration_missing")
        identifier(values["tenant_id"])
        ledger_options = {"schema_version": 2}
        maintenance = env.get("AVERON_AI_DURABLE_MAINTENANCE_ROOT", "").strip()
        if maintenance:
            ledger_options["maintenance_root"] = Path(maintenance)
        dispatcher = await DurableDispatcher.open(
            values["ledger_root"], installation_id=values["installation_id"],
            evidence_root=values["evidence_root"], enabled=True, job_managed=True,
            **ledger_options,
        )
        scheduler = None
        try:
            if not dispatcher.startup or not dispatcher.startup["admission_open"]:
                raise CoordinationError("durable_startup_recovery_blocked")
            execution_store = PrivateExecutionStore(values["execution_root"], values["installation_id"])
            store = DurableJobStore(dispatcher.ledger, execution_store)
            resolver = TrustedDocumentResolver(
                store, workspace_service, tenant_id=values["tenant_id"], is_admin=is_admin,
            )
            runtime_holder = {}

            def adapter_factory(job):
                runtime = runtime_holder["runtime"]
                plain, current_config = runtime._build_plain_adapter(
                    user_context=job.execution.user_context, page_count=job.execution.page_count)
                regions = {page.page_number: page.crop for page in job.execution.pages
                           if page.crop is not None}
                if regions:
                    current_config = current_config.model_copy(update={"page_regions": regions})
                if current_config != job.config:
                    raise CoordinationError("scheduler_snapshot_mismatch")
                binding, billing_revision, quota_revisions = runtime._active_binding(
                    job.binding, client_config=plain.client.config)
                if binding != job.binding:
                    raise CoordinationError("scheduler_snapshot_mismatch")
                client = QwenVisionClient(
                    plain.client.config, transport=runtime.transport,
                    dispatch_boundary=runtime.dispatcher,
                )
                return DurableQwenVisionAdapter(
                    client, dispatcher=runtime.dispatcher,
                    dispatch_binding=DispatchBinding(job.run, binding, billing_revision,
                                                     quota_revisions, job.config.pricing),
                    quota_registry=runtime.quota_registry,
                    requests_per_minute=job.config.requests_per_minute,
                    tokens_per_minute=job.config.tokens_per_minute,
                    input_token_upper_bound=plain.input_token_upper_bound,
                    pricing_profile_id=job.config.pricing.profile_id,
                    user_context=job.execution.user_context,
                )

            scheduler = BoundedFairScheduler(
                dispatcher, store, resolver, adapter_factory, limits=limits or WorkerLimits(),
                offline_testing=offline_testing, renderer=renderer, lease_acquire=document_lease,
            )
            runtime = cls(
                dispatcher, store, execution_store, resolver, scheduler,
                tenant_id=values["tenant_id"], workspace_service=workspace_service,
                settings_supplier=settings_supplier, secret_store=secret_store,
                document_lease=document_lease, is_admin=is_admin, on_report=on_report,
                environ=env, transport=transport,
            )
            runtime.quota_registry = QwenVisionQuotaRegistry()
            runtime_holder["runtime"] = runtime
            await runtime._resume_safe_jobs()
            runtime._serve_task = asyncio.create_task(runtime._serve(), name="ai-first-durable-scheduler")
            return runtime
        except BaseException:
            if scheduler is not None:
                # Startup recovery runs before the serving task is created, so
                # this shutdown has no page work to drain; it only releases the
                # scheduler registration and its bounded worker executor.
                await scheduler.shutdown(grace_s=5)
            await dispatcher.aclose()
            await asyncio.to_thread(dispatcher.ledger.close)
            from .pdf_render_worker import shutdown_renderer_pool
            await asyncio.to_thread(shutdown_renderer_pool)
            raise

    def _build_plain_adapter(self, *, user_context, page_count):
        return build_live_qwen_runtime(
            settings=self.settings_supplier(), secret_store=self.secret_store,
            quota_registry=QwenVisionQuotaRegistry(), user_context=user_context,
            page_count=page_count, environ=self.environ,
        )

    def _active_binding(self, expected=None, *, client_config=None):
        if client_config is None:
            raise CoordinationError("credential_binding_required")
        target = target_digest(client_config)
        rows = self.store._read(lambda connection: connection.execute(
                "SELECT body_json,digest FROM credential_bindings WHERE active=1 ORDER BY binding_id,revision"
            ).fetchall())
        matches = []
        import json
        for row in rows:
            try:
                value = json.loads(row["body_json"])
                value["quota_scope_ids"] = tuple(value["quota_scope_ids"])
                binding = Binding(**value)
            except (TypeError, ValueError, KeyError):
                raise CoordinationError("credential_binding_corrupt") from None
            if binding.target_digest != target:
                continue
            # The caller supplies the settings-derived tag through the adapter
            # client. No credential material is persisted here.
            tag = credential_tag(client_config, binding.credential_generation)
            if binding.credential_tag == tag and binding.fingerprint == row["digest"]:
                matches.append(binding)
        if len(matches) != 1 or (expected is not None and matches[0] != expected):
            raise CoordinationError("credential_binding_unavailable")
        binding = matches[0]
        billing, quotas = self.store._read(lambda connection: (
            connection.execute(
                "SELECT bs.revision AS billing_revision,cb.active,bs.blocked AS billing_blocked"
                " FROM credential_bindings cb"
                " JOIN billing_scopes bs ON bs.scope_id=cb.billing_scope_id"
                " WHERE cb.binding_id=? AND cb.revision=? AND cb.active=1",
                (binding.binding_id, binding.revision),
            ).fetchone(),
            connection.execute(
                "SELECT q.scope_id,q.revision,q.blocked FROM quota_scopes q"
                " JOIN binding_quotas b ON b.quota_scope_id=q.scope_id"
                " WHERE b.binding_id=? AND b.binding_revision=? ORDER BY q.scope_id",
                (binding.binding_id, binding.revision),
            ).fetchall(),
        ))
        if (billing is None or len(quotas) != len(binding.quota_scope_ids)
                or tuple(row["scope_id"] for row in quotas) != binding.quota_scope_ids):
            raise CoordinationError("credential_binding_unavailable")
        if billing["billing_blocked"] or any(row["blocked"] for row in quotas):
            raise CoordinationError("needs_reconciliation")
        return binding, billing["billing_revision"], tuple((row["scope_id"], row["revision"]) for row in quotas)

    def _binding_for_plain(self, adapter):
        return self._active_binding(client_config=adapter.client.config)

    async def submit(self, workspace, *, owner_id, pages, retry_pages=(), user_context="",
                     crop=None, start_new_run=False):
        if self._closing or self._closed or self._fatal:
            raise CoordinationError("durable_runtime_unavailable")
        async with self._submit_lock:
            await self._publish_prior_terminal(workspace.document_id)
            access_store = AIWorkspaceStore(workspace.root)
            access_store.ensure()
            access = access_store.read("access.json")
            if (type(access) is not dict or access.get("version") != 1
                    or type(access.get("owner_id")) is not str
                    or type(access.get("legacy_reviewer_ids")) is not list
                    or any(type(item) is not str for item in access["legacy_reviewer_ids"])):
                raise CoordinationError("document_authorization_mismatch")
            authorized = (owner_id in (access["owner_id"], *access["legacy_reviewer_ids"])
                          or self.is_admin(self.tenant_id, owner_id))
            if not authorized:
                raise CoordinationError("document_authorization_mismatch")
            source = workspace.pdf_path
            try:
                _reject_reparse(workspace.root)
                verify_private_path(source, directory=False)
                before = source.stat()
                digest, page_count = await inspect_source_async(source)
                after = source.stat()
            except Exception:
                raise CoordinationError("document_source_unverified") from None
            if ((before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
                    or not 1 <= page_count <= 10_000
                    or type(pages) not in (tuple, list) or not pages
                    or any(type(number) is not int or not 1 <= number <= page_count for number in pages)):
                raise CoordinationError("document_source_changed")
            plain, config = self._build_plain_adapter(user_context=user_context, page_count=page_count)
            if crop is not None:
                page_number, x, y, width, height = crop
                config = config.model_copy(update={"page_regions": {
                    page_number: (x, y, width, height),
                }})
            binding, _billing_revision, _quota_revisions = self._binding_for_plain(plain)
            selected = tuple(sorted(set(pages)))
            retry = set(retry_pages)
            if not retry.issubset(selected):
                raise CoordinationError("invalid_page_selection")
            prior = access_store.read("report.json")
            prior_draft = access_store.read("transcription.json")
            work_pages = list(selected)
            if prior and prior_draft and not start_new_run:
                try:
                    prior_config = self._stored_config(prior)
                    same_processing = prior_config.processing_fingerprint() == config.processing_fingerprint()
                    old_states = {int(item["page_number"]): item["state"] for item in prior.get("pages", [])}
                    if same_processing:
                        work_pages = [number for number in selected if number in retry or
                                      old_states.get(number, "pending") in {"pending", "running"}]
                except (TypeError, ValueError, KeyError):
                    raise CoordinationError("ai_first_previous_projection_invalid") from None
            if not work_pages:
                raise CoordinationError("no_retryable_pages_selected")
            if len(work_pages) > config.max_requests:
                raise CoordinationError("local_request_limit_exceeded")
            # PDF inspection yielded to the scheduler. Publish a prior run if
            # it became terminal during that await, before advancing the
            # document generation. From here through submit there are no
            # awaits, so a running job cannot roll up between this check and
            # DurableJobStore's active-job transaction.
            await self._publish_prior_terminal(workspace.document_id)
            operation_id = uuid4().hex
            run_id = uuid4().hex
            stat = after
            actor_digest = fingerprint({
                "tenant": self.tenant_id, "owner": owner_id, "document": workspace.document_id,
                "generation": 1, "source": digest, "size": stat.st_size,
                "mtime": stat.st_mtime_ns, "pages": page_count, "access": fingerprint(access),
            })
            with self.dispatcher.ledger._transaction(self.dispatcher._owner) as (connection, _stamp, _meta):
                active = connection.execute(
                    "SELECT 1 FROM durable_jobs WHERE tenant_id=? AND document_id=?"
                    " AND state IN ('preparing_input','queued','running','cancelling','paused_restart','blocked') LIMIT 1",
                    (self.tenant_id, workspace.document_id),
                ).fetchone()
                if active is not None:
                    raise CoordinationError("durable_document_busy")
                unknown = connection.execute(
                    "SELECT DISTINCT a.page_number,a.state FROM attempts a JOIN runs r USING(run_id)"
                    " WHERE r.tenant_id=? AND r.document_id=? AND a.state IN ('intent','unknown')",
                    (self.tenant_id, workspace.document_id),
                ).fetchall()
                if any(row["page_number"] in work_pages for row in unknown):
                    raise CoordinationError("unknown_outcome_not_resumable")
                old = connection.execute(
                    "SELECT generation FROM documents WHERE tenant_id=? AND document_id=?",
                    (self.tenant_id, workspace.document_id),
                ).fetchone()
                generation = 1 if old is None else old["generation"] + 1
            actor_digest = fingerprint({
                "tenant": self.tenant_id, "owner": owner_id, "document": workspace.document_id,
                "generation": generation, "source": digest, "size": stat.st_size,
                "mtime": stat.st_mtime_ns, "pages": page_count, "access": fingerprint(access),
            })
            from .durable_job_contracts import _verified_document_context
            actor = _verified_document_context(
                tenant_id=self.tenant_id, owner_id=owner_id, document_id=workspace.document_id,
                generation=generation, source_digest=digest, source_size_bytes=stat.st_size,
                source_mtime_ns=stat.st_mtime_ns, page_count=page_count,
                source_path=source.absolute(), authorization_digest=actor_digest,
            )
            run = Run(run_id, self.tenant_id, workspace.document_id, generation, digest,
                configuration_digest(config, binding), rub_units(config.max_budget_rub),
                min(config.max_requests, len(work_pages)))
            financial = FinancialSnapshotInput(run, config, binding)
            descriptor = plain.descriptor
            profile = ExecutionProfile(descriptor.provider_id, descriptor.model_id, descriptor.model_version,
                descriptor.schema_version, descriptor.prompt_version, _PROMPT)
            page_selections = []
            for number in work_pages:
                selected_crop = (crop if crop is not None and crop[0] == number else None)
                page_selections.append(PageSelection(number, selected_crop[1:] if selected_crop else None))
            request = SubmissionRequest(operation_id, workspace.document_id, tuple(page_selections), user_context)
            receipt = self.store.submit(actor, request, financial=financial,
                execution_profile=profile,
                register_run_operation_id=uuid5(UUID(run_id), "averon-b35a-register-run-v1").hex,
                owner=self.dispatcher._owner)
            run_selection_failed = False
            if start_new_run:
                try:
                    access_store.select_run(workspace.document_id, new_run=True)
                except Exception:
                    # T0 is durable and already accepted. A private legacy
                    # checkpoint selection error cannot turn it into a rejected job.
                    run_selection_failed = True
            return {
                "id": receipt.job_id, "lane": "document", "kind": "ai_first_recognition",
                "status": "queued", "current": 0, "total": len(work_pages),
                "message": ("Запуск принят в очередь durable scheduler" if run_selection_failed
                            else "В очереди durable scheduler"), "result": None,
                "error": None, "error_code": None, "created_at": _utc_now(),
                "started_at": None, "finished_at": None,
            }

    @staticmethod
    def _stored_config(report):
        from .orchestration import OrchestrationConfig
        return OrchestrationConfig.model_validate(report["config"])

    async def _resume_safe_jobs(self):
        cursor = ""
        while True:
            rows = self.store._read(lambda connection: connection.execute(
                "SELECT job_id FROM durable_jobs WHERE tenant_id=? AND state='paused_restart'"
                " AND job_id>? ORDER BY job_id LIMIT 64", (self.tenant_id, cursor),
            ).fetchall())
            if not rows:
                return
            for row in rows:
                cursor = row["job_id"]
                try:
                    job = await self.resolver.load_job(job_id=cursor)
                    status = await asyncio.to_thread(self.store.get_status, job.actor, cursor)
                    if any(page.state == "unknown_outcome" for page in status.pages):
                        continue
                    operation_id = uuid5(UUID(cursor[3:]), f"b35a-safe-restart-resume:{status.revision}").hex
                    await asyncio.to_thread(self.store.resume, job.actor, cursor, operation_id, status.revision)
                except CoordinationError as exc:
                    if exc.code in {"unknown_outcome_not_resumable", "job_not_resumable",
                                    "document_generation_changed", "document_authorization_mismatch"}:
                        continue
                    raise

    async def _publish_prior_terminal(self, document_id):
        row = self.store._read(lambda connection: connection.execute(
            "SELECT j.job_id FROM durable_jobs j JOIN documents d"
            " ON d.tenant_id=j.tenant_id AND d.document_id=j.document_id"
            " WHERE j.tenant_id=? AND j.document_id=? AND j.run_id=d.active_run_id"
            " AND j.state IN ('completed','completed_with_errors','cancelled','failed','blocked')"
            " ORDER BY j.generation DESC LIMIT 1", (self.tenant_id, document_id),
        ).fetchone())
        if row is None:
            return
        try:
            release = self.document_lease(document_id)
        except FileNotFoundError:
            raise CoordinationError("document_source_unverified") from None
        try:
            await self._publish_job(row["job_id"])
        except Exception:
            raise CoordinationError("prior_result_publication_required") from None
        finally:
            release()

    async def _serve(self):
        while not self._stop.is_set():
            try:
                await self.scheduler.run_until_idle()
                await self._publish_terminal_jobs()
            except CoordinationError as exc:
                self._fatal = exc.code
                self.scheduler.stopping.set()
                return
            except asyncio.CancelledError:
                self.scheduler.stopping.set()
                raise
            except Exception:
                # Fail closed after losing the background admission loop. Keep
                # the dispatcher lease alive until explicit runtime shutdown.
                self._fatal = "durable_scheduler_failed"
                self.scheduler.stopping.set()
                return
            await asyncio.sleep(0.05)

    def _terminal_job_ids(self, after_document=""):
        return self.store._read(lambda connection: connection.execute(
            "SELECT j.job_id,j.document_id FROM durable_jobs j JOIN documents d"
            " ON d.tenant_id=j.tenant_id AND d.document_id=j.document_id"
            " WHERE j.tenant_id=? AND j.run_id=d.active_run_id AND j.state IN "
            "('completed','completed_with_errors','cancelled','failed','blocked')"
            " AND j.document_id>? ORDER BY j.document_id LIMIT 64",
            (self.tenant_id, after_document),
        ).fetchall())

    async def _publish_terminal_jobs(self):
        if time.monotonic() - self._last_publication_scan < 0.5:
            return
        self._last_publication_scan = time.monotonic()
        async with self._submit_lock:
            cursor = ""
            while True:
                rows = self._terminal_job_ids(cursor)
                if not rows:
                    break
                for row in rows:
                    cursor = row["document_id"]
                    try:
                        release = self.document_lease(cursor)
                    except FileNotFoundError:
                        continue
                    try:
                        await self._publish_job(row["job_id"])
                        self._publication_failures.pop(row["job_id"], None)
                    except CoordinationError as exc:
                        self._publication_failures[row["job_id"]] = exc.code
                    except Exception:
                        self._publication_failures[row["job_id"]] = "result_publication_failed"
                    finally:
                        release()

    async def _publish_job(self, job_id):
        resolved = await self.resolver.load_job(job_id=job_id)
        workspace = self.workspace_service.get(resolved.actor.document_id)
        state_store = AIWorkspaceStore(workspace.root)
        current = state_store.read("report.json")
        status, pages = await self._all_status(resolved.actor, job_id)
        progress = {str(page.page_number): page.state for page in pages}
        projection = {
            "version": 1,
            "job_id": status.job_id,
            "run_id": status.run_id,
            "generation": status.generation,
            "revision": status.revision,
            "state": status.state,
            "pages": [
                {"page_number": page.page_number, "revision": page.revision,
                 "state": page.state, "safe_code": page.safe_code,
                 "result_bytes": page.result_bytes}
                for page in pages
            ],
        }
        if (current and current.get("run_id") == resolved.run.run_id
                and current.get("durable_projection") == projection
                and state_store.read("transcription.json") is not None
                and state_store.read("progress.json") == progress):
            return
        attempts = await self._read_attempt_evidence(resolved.run, pages, status)
        region_points = {}
        if resolved.config.page_regions:
            region_points = await page_region_points_async(
                resolved.actor.source_path, resolved.config.page_regions)
        report = await asyncio.to_thread(
            self._build_report, resolved, status, pages, current,
            state_store.read("transcription.json"), attempts, region_points,
        )
        # Keep scheduler states such as blocked, quota_wait and cancelled in
        # the existing progress projection; PageRunRecord has a smaller legacy
        # vocabulary and is only the human-review representation.
        self.on_report(workspace.document_id, state_store, report, progress, projection)

    async def _all_status(self, actor, job_id):
        pages, after, revision = [], 0, None
        while True:
            snapshot = await asyncio.to_thread(
                self.store.get_status, actor, job_id, page_after=after, page_limit=100,
                expected_revision=revision,
            )
            if revision is not None and snapshot.revision != revision:
                raise CoordinationError("status_revision_changed")
            revision = snapshot.revision
            pages.extend(snapshot.pages)
            if snapshot.next_page_cursor is None:
                return snapshot, tuple(pages)
            after = snapshot.next_page_cursor

    def _build_report(self, resolved, status, page_statuses, previous_report,
                      previous_draft_data, attempts, region_points):
        from .assembly import assemble_document_draft, failed_page
        from .contracts import AIDocumentDraft
        from .orchestration import OrchestrationConfig

        run, config, execution = resolved.run, resolved.config, resolved.execution
        previous_draft = None
        previous_pages = {}
        if previous_report and previous_draft_data:
            try:
                previous_draft = AIDocumentDraft.model_validate(previous_draft_data)
                old_config = OrchestrationConfig.model_validate(previous_report["config"])
                old_adapter = previous_report["adapter"]
                if (old_config.processing_fingerprint() == config.processing_fingerprint()
                        and old_adapter.get("provider_id") == execution.provider_id
                        and old_adapter.get("model_id") == execution.model_id
                        and old_adapter.get("model_version") == execution.model_version
                        and old_adapter.get("schema_version") == execution.schema_version
                        and old_adapter.get("prompt_version") == execution.prompt_version):
                    previous_pages = {item["page_number"]: item for item in previous_report.get("pages", [])}
                else:
                    previous_draft = None
            except (TypeError, ValueError, KeyError):
                previous_draft = None
        prior_extractions = ({page.page_number: page for page in previous_draft.pages}
                             if previous_draft is not None else {})
        page_by_number = {page.page_number: page for page in page_statuses}
        ordered_records = []
        extractions = []
        for number in range(1, execution.page_count + 1):
            page_status = page_by_number.get(number)
            evidence = attempts.get(number)
            old_record = previous_pages.get(number)
            old_extraction = prior_extractions.get(number)
            if evidence is not None:
                extraction = evidence["extraction"]
                state = self._review_page_state(page_status, extraction)
                code = (page_status.safe_code if page_status is not None else None)
                if state == "failed" and not code:
                    code = "page_failed"
                record = PageRunRecord(
                    page_number=number, state=state, attempts=evidence["attempts"],
                    extraction=extraction,
                    provider_id=execution.provider_id, model_id=execution.model_id,
                    model_version=execution.model_version, prompt_version=execution.prompt_version,
                    schema_version=execution.schema_version,
                    configuration_fingerprint=run.config_digest,
                    updated_at=status.updated_at,
                )
                if (old_record and old_extraction is not None
                        and previous_report.get("run_id") != run.run_id):
                    try:
                        old = PageRunRecord.model_validate({**old_record, "extraction": old_extraction})
                        record = record.model_copy(update={"attempts": [*old.attempts, *record.attempts]})
                    except (TypeError, ValueError):
                        pass
                extraction = record.extraction
            elif page_status is not None:
                record, extraction = self._record_without_evidence(
                    number, page_status, status, execution, previous_pages, old_extraction,
                    evidence["attempts"] if evidence is not None else ())
            elif old_record and old_extraction is not None:
                record = PageRunRecord.model_validate({**old_record, "extraction": old_extraction})
                extraction = old_extraction
            else:
                record = PageRunRecord(page_number=number, state="pending", updated_at=status.updated_at)
                extraction = failed_page("pdf-sha256:" + run.source_digest, number, "page_not_processed")
            ordered_records.append(record)
            if extraction is None:
                code = (record.attempts[-1].safe_error_code if record.attempts else None) or "page_not_processed"
                extraction = failed_page("pdf-sha256:" + run.source_digest, number, code)
            extractions.append(extraction)
        regions = {}
        if config.page_regions:
            regions = {
                "page_regions": {str(number): list(value) for number, value in config.page_regions.items()},
                "region_coordinate_system": "normalized_pdf_page",
                "page_region_pdf_points": region_points,
            }
        descriptor = AdapterDescriptor(
            provider_id=execution.provider_id, model_id=execution.model_id,
            model_version=execution.model_version, schema_version=execution.schema_version,
            prompt_version=execution.prompt_version,
            parameters={"coordination_protocol": "durable-job-v1",
                        "pricing_profile_id": config.pricing.profile_id},
        )
        draft = assemble_document_draft(
            "pdf-sha256:" + run.source_digest, extractions,
            requested_pages=range(1, execution.page_count + 1),
            source_envelope={"source_sha256": run.source_digest, "page_count": execution.page_count,
                "run_id": run.run_id, "adapter_fingerprint": descriptor.fingerprint,
                "processing_fingerprint": config.processing_fingerprint(), **regions},
        )
        # Financial totals belong to this immutable B1 run only. Older page
        # attempts remain attached to reused review rows for audit/history,
        # but their settled amounts are not charged to the new run projection.
        current_attempts = [attempt for item in attempts.values() for attempt in item["attempts"]
                            if attempt.dispatched_at is not None or attempt.request_started]
        unknown_cost = sum(
            (attempt.reserved_cost_rub or config.max_budget_rub
             for attempt in current_attempts if attempt.actual_cost_rub is None),
            Decimal(0),
        )
        has_unknown_cost = any(attempt.actual_cost_rub is None for attempt in current_attempts)
        actual_cost = None if not current_attempts or has_unknown_cost else sum(
            (attempt.actual_cost_rub or Decimal(0) for attempt in current_attempts), Decimal(0))
        if status.state == "cancelled":
            report_state = "cancelled"
        elif (status.state == "completed" and all(record.state == "completed"
                and record.extraction is not None
                and record.extraction.status in {"extracted", "no_specification"}
                for record in ordered_records)):
            report_state = "completed"
        else:
            report_state = "completed_with_errors"
        return OrchestrationReport(
            status=report_state, run_id=run.run_id, adapter=descriptor, config=config,
            source_document_id="pdf-sha256:" + run.source_digest, source_sha256=run.source_digest,
            source_integrity_verified=True, expected_page_count=execution.page_count,
            pages=ordered_records, draft=draft,
            elapsed_s=_elapsed_seconds(status.created_at, status.finished_at or status.updated_at),
            max_parallel_requests=1, max_inflight_image_count=1, max_inflight_image_bytes=0,
            actual_cost_rub=actual_cost, reserved_unknown_cost_rub=unknown_cost,
            actual_input_tokens=self._sum_usage(current_attempts, "input_tokens"),
            actual_output_tokens=self._sum_usage(current_attempts, "output_tokens"),
            actual_reasoning_tokens=self._sum_usage(current_attempts, "reasoning_tokens"),
        )

    @staticmethod
    def _sum_usage(attempts, name):
        if not attempts or any(item.usage is None or getattr(item.usage, name) is None for item in attempts):
            return None
        return sum(getattr(item.usage, name) for item in attempts)

    def _record_without_evidence(self, number, page_status, status, execution,
                                 previous_pages, old_extraction, attempts=()):
        old = previous_pages.get(number)
        if old is not None and old_extraction is not None and page_status.state in {"queued", "quota_wait"}:
            return PageRunRecord.model_validate({**old, "extraction": old_extraction}), old_extraction
        if page_status.state in {"unknown_outcome", "intent", "send_committed", "settlement_pending"}:
            state, code = "unknown_outcome", "dispatch_unknown"
        elif page_status.state == "incomplete":
            state, code = "failed", page_status.safe_code or "result_invalid"
        elif page_status.state in {"completed", "failed", "blocked", "cancelled"}:
            state, code = "failed", page_status.safe_code or "result_invalid"
        else:
            state, code = "pending", page_status.safe_code or "page_not_processed"
        now = status.finished_at or status.updated_at
        return PageRunRecord(page_number=number, state=state, attempts=list(attempts), updated_at=now), None

    @staticmethod
    def _review_page_state(page_status, extraction):
        if page_status is not None:
            if page_status.state == "unknown_outcome":
                return "unknown_outcome"
            if page_status.state == "completed" and extraction is not None:
                return "completed" if extraction.status in {"extracted", "no_specification"} else "failed"
            if page_status.state == "incomplete" and extraction is not None:
                return "incomplete" if extraction.status == "incomplete" else "failed"
            if page_status.state in {"failed", "blocked", "cancelled"}:
                return "failed"
        if extraction is not None:
            if extraction.status == "incomplete":
                return "incomplete"
            if extraction.status in {"extracted", "no_specification"}:
                return "completed"
        return "failed"

    async def _read_attempt_evidence(self, run, page_statuses, status):
        history = await asyncio.to_thread(
            self.dispatcher.ledger.checkpoint_attempts, self.dispatcher._owner, run)
        by_page = {}
        page_by_number = {page.page_number: page for page in page_statuses}
        observed_at = status.updated_at
        for raw in history:
            attempt_id = raw["attempt_id"]
            payload = await asyncio.to_thread(self.dispatcher.evidence.read, attempt_id)
            if payload is not None:
                await asyncio.to_thread(self.dispatcher.ledger.validate_job_evidence,
                                        self.dispatcher._owner, payload)
            if raw["state"] == "terminal" and payload is None:
                page_status = page_by_number.get(raw["page_number"])
                if (page_status is None or page_status.state != "failed"
                        or page_status.safe_code != "evidence_missing"):
                    raise CoordinationError("result_evidence_missing")
                # R-10 may retain a B1 terminal while integrity recovery marks
                # its missing final evidence as failed. Keep only B1 facts; no
                # extraction, usage, HTTP proof or synthetic successful result.
                page_attempt = PageAttempt(
                    state="failed", started_at=status.created_at,
                    dispatch_intent_at=observed_at, dispatched_at=observed_at,
                    finished_at=observed_at, request_started=True,
                    reserved_input_tokens=raw["input_tokens"],
                    reserved_output_tokens=raw["output_tokens"],
                    reserved_cost_rub=units_rub(raw["reserve_units"]),
                    actual_cost_rub=units_rub(raw["actual_units"]),
                    safe_error_code="evidence_missing",
                    elapsed_s=_elapsed_seconds(status.created_at, observed_at),
                )
                extraction = None
            elif payload is not None:
                item = payload["attempt"]
                if (item["run_id"] != run.run_id or item["page_number"] != raw["page_number"]
                        or payload["outcome"]["attempt_id"] != raw["attempt_id"]
                        or payload["outcome"]["state"] != "terminal"
                        or raw["state"] != "terminal"):
                    raise CoordinationError("result_evidence_identity_mismatch")
                from .orchestration import AdapterPageResult
                result = AdapterPageResult.model_validate(payload["result"]) if payload["result"] else None
                extraction = result.extraction if result is not None else None
                usage_raw = payload["proof"].get("usage")
                usage = TokenUsage.model_validate(usage_raw) if usage_raw else None
                page_status = page_by_number.get(raw["page_number"])
                state = self._review_page_state(page_status, extraction)
                code = page_status.safe_code if page_status is not None else None
                if state in {"incomplete", "failed"} and not code:
                    code = "transcription_incomplete" if state == "incomplete" else "page_failed"
                # B1 retains monotonic attempt receipts rather than wall-clock
                # timestamps. Use the durable projection timestamp instead of
                # inventing per-attempt times that the ledger does not contain.
                page_attempt = PageAttempt(
                    state=state, started_at=status.created_at, dispatch_intent_at=observed_at,
                    dispatched_at=observed_at, finished_at=observed_at, request_started=True,
                    reserved_input_tokens=raw["input_tokens"], reserved_output_tokens=raw["output_tokens"],
                    reserved_cost_rub=units_rub(raw["reserve_units"]),
                    actual_cost_rub=units_rub(raw["actual_units"]), usage=usage,
                    http_status=(result.http_status if result is not None else payload["proof"].get("status")),
                    finish_reason=(result.finish_reason if result is not None else None),
                    request_latency_ms=(result.request_latency_ms if result is not None else None),
                    safe_error_code=code, elapsed_s=_elapsed_seconds(status.created_at, observed_at),
                )
            elif raw["state"] != "terminal":
                page_status = page_by_number.get(raw["page_number"])
                # Anything beyond a proven not_sent receipt is ambiguous for
                # human projection; never infer that it was safe to retry.
                state = ("failed" if raw["state"] == "not_sent" else "unknown_outcome")
                code = ("not_sent_pre_gate" if state == "failed" else "dispatch_unknown")
                page_attempt = PageAttempt(
                    state=state, started_at=status.created_at, finished_at=observed_at,
                    dispatch_intent_at=(observed_at if state == "unknown_outcome" else None),
                    dispatched_at=(observed_at if state == "unknown_outcome" else None),
                    request_started=state == "unknown_outcome",
                    reserved_input_tokens=raw["input_tokens"], reserved_output_tokens=raw["output_tokens"],
                    reserved_cost_rub=units_rub(raw["reserve_units"]),
                    actual_cost_rub=units_rub(raw["actual_units"]),
                    safe_error_code=code, elapsed_s=_elapsed_seconds(status.created_at, observed_at),
                )
                extraction = None
            bucket = by_page.setdefault(raw["page_number"], {"attempts": [], "extraction": None})
            bucket["attempts"].append(page_attempt)
            if payload is not None and extraction is not None:
                bucket["extraction"] = extraction
        result = {}
        for number, history_item in by_page.items():
            result[number] = history_item
        return result

    def _owned_status(self, job_id, owner_id):
        def query(connection):
            job = connection.execute(
                "SELECT j.job_id,j.document_id,j.run_id,j.generation,j.state,j.revision,j.created_at,j.updated_at,j.finished_at"
                " FROM durable_jobs j WHERE j.job_id=? AND j.tenant_id=? AND j.owner_id=?",
                (job_id, self.tenant_id, owner_id),
            ).fetchone()
            if job is None:
                raise CoordinationError("durable_job_not_found")
            pages = connection.execute(
                "SELECT page_number,state,safe_code FROM durable_job_pages WHERE job_id=? ORDER BY page_number",
                (job_id,),
            ).fetchall()
            return {**dict(job), "pages": tuple(dict(page) for page in pages)}
        return self.store._read(query)

    def public_job(self, job_id, owner_id):
        job = self._owned_status(job_id, owner_id)
        workspace = self.workspace_service.get(job["document_id"])
        report = AIWorkspaceStore(workspace.root).read("report.json")
        published = bool(report and report.get("run_id") and report.get("run_id") ==
                         self.store._read(lambda c: c.execute(
                             "SELECT run_id FROM durable_jobs WHERE job_id=? AND tenant_id=? AND owner_id=?",
                             (job_id, self.tenant_id, owner_id)).fetchone()[0]))
        terminal = job["state"] in _TERMINAL_JOB_STATES
        failure = self._publication_failures.get(job_id)
        current_generation = self.store._read(lambda connection: connection.execute(
            "SELECT generation FROM documents WHERE tenant_id=? AND document_id=?",
            (self.tenant_id, job["document_id"]),
        ).fetchone()[0])
        superseded = job["generation"] < current_generation
        if terminal and published:
            status = ("cancelled" if job["state"] == "cancelled" else
                      "failed" if job["state"] in {"failed", "blocked"} else "completed")
            result = {
                "workflow": "ai_first", "mode": "qwen", "status": report.get("status"),
                "completed_pages": sum(item.get("state") == "completed" for item in report.get("pages", [])),
                "total_pages": len(report.get("pages", [])),
                "cost_rub": str(report["actual_cost_rub"]) if report.get("actual_cost_rub") is not None else None,
                "billing": "b1_authoritative",
            }
            message = ("Распознавание сохранено для проверки" if status == "completed" else
                       "Задание отменено" if status == "cancelled" else
                       "Задание завершилось с ошибкой")
        elif terminal and failure:
            status, result, message = "failed", None, "Не удалось опубликовать результат durable job"
        elif terminal and superseded:
            status = ("cancelled" if job["state"] == "cancelled" else
                      "failed" if job["state"] in {"failed", "blocked"} else "completed")
            result = {
                "workflow": "ai_first", "mode": "qwen", "status": job["state"],
                "completed_pages": sum(item["state"] == "completed" for item in job["pages"]),
                "total_pages": len(job["pages"]), "billing": "b1_authoritative",
            }
            message = "Результат запуска сохранён в истории документа"
        else:
            status, result = ("queued" if job["state"] in {"queued", "paused_restart", "preparing_input"}
                              else "running"), None
            message = "Выполняется durable обработка страниц"
        complete_states = {"completed", "incomplete", "failed", "cancelled", "unknown_outcome", "blocked"}
        return {
            "id": job_id, "lane": "document", "kind": "ai_first_recognition", "status": status,
            "current": sum(item["state"] in complete_states for item in job["pages"]),
            "total": len(job["pages"]), "message": message, "result": result,
            "error": (failure or ("durable_job_failed" if job["state"] in {"failed", "blocked"} else None))
                if status == "failed" else None,
            "error_code": (failure or ("durable_job_failed" if job["state"] in {"failed", "blocked"} else None))
                if status == "failed" else None,
            "created_at": job["created_at"], "started_at": None, "finished_at": job["finished_at"],
        }

    def progress(self, document_id, owner_id):
        row = self.store._read(lambda connection: connection.execute(
            "SELECT j.job_id,j.owner_id FROM durable_jobs j JOIN documents d"
            " ON d.tenant_id=j.tenant_id AND d.document_id=j.document_id"
            " WHERE j.tenant_id=? AND j.document_id=? AND j.run_id=d.active_run_id"
            " ORDER BY j.generation DESC LIMIT 1",
            (self.tenant_id, document_id),
        ).fetchone())
        if row is None:
            return None
        if row["owner_id"] != owner_id and not self.is_admin(self.tenant_id, owner_id):
            # The existing workspace ACL admits legacy reviewers as well as
            # the job owner. Keep durable progress available to those same
            # reviewers without widening job polling or trusting caller paths.
            try:
                workspace = self.workspace_service.get(document_id)
                access = AIWorkspaceStore(workspace.root).read("access.json")
            except (FileNotFoundError, RuntimeError, ValueError):
                access = None
            if (type(access) is not dict or access.get("version") != 1
                    or type(access.get("owner_id")) is not str
                    or type(access.get("legacy_reviewer_ids")) is not list
                    or any(type(item) is not str for item in access["legacy_reviewer_ids"])
                    or owner_id not in (access["owner_id"], *access["legacy_reviewer_ids"])):
                raise CoordinationError("durable_job_not_found")
        job = self._owned_status(row["job_id"], row["owner_id"])
        return {str(item["page_number"]): item["state"] for item in job["pages"]}

    async def cancel(self, job_id, owner_id):
        job_status = self._owned_status(job_id, owner_id)
        if job_status["state"] in _TERMINAL_JOB_STATES:
            return {"cancel_requested": False, "status": self.public_job(job_id, owner_id)["status"]}
        resolved = await self.resolver.load_job(job_id=job_id)
        if (resolved.actor.tenant_id, resolved.actor.owner_id) != (self.tenant_id, owner_id):
            raise CoordinationError("durable_job_not_found")
        operation_id = uuid5(UUID(job_id[3:]), f"b35a-cancel:{job_status['revision']}").hex
        await asyncio.to_thread(self.store.cancel, resolved.actor, job_id, operation_id, job_status["revision"])
        try:
            await self.scheduler.pause(job_id)
        except CoordinationError:
            pass
        return {"cancel_requested": True, "status": self.public_job(job_id, owner_id)["status"]}

    async def close(self, *, grace_s=30.0):
        if self._closed:
            return {"drained": True, "outstanding": 0}
        self._closing = True
        self._stop.set()
        result = await self.scheduler.shutdown(grace_s=grace_s)
        if not result["drained"]:
            # Keep dispatcher, sender and heartbeat alive until the active call
            # settles. Releasing the owner lease here could admit a second POST.
            return result
        if self._serve_task is not None:
            await self._serve_task
        from .pdf_render_worker import shutdown_renderer_pool
        await asyncio.to_thread(shutdown_renderer_pool)
        await self.dispatcher.aclose()
        await asyncio.to_thread(self.dispatcher.ledger.close)
        self._closed = True
        return result
