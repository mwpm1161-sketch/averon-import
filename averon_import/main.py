from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import webbrowser
from decimal import Decimal
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import uvicorn
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, ValidationError, field_validator, model_validator
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from typing import Any, Literal

from averon_import import __version__
from averon_import.ai import AiCorrectionService, SmartAIIntegration
from averon_import.ai.provider import OpenAICompatibleProvider
from averon_import.core.constants import (
    ALL_COLUMNS,
    APP_NAME,
    APP_VERSION,
    DEFAULT_EXPORT_COLUMNS,
    DEVELOPER,
    ROW_TYPES,
    STATUSES,
)
from averon_import.core.schemas import ExportRequest, RecognitionRequest, SaveRowsRequest
from averon_import.services.account_auth import (
    AccountDisabled,
    AccountRepository,
    AdminAccountProtected,
    DEFAULT_SESSION_TTL_SECONDS,
    DuplicateUsername,
    LazyAccountRepository,
    StaleUserVersion,
    UserNotFound,
    dummy_password_verification,
    normalize_username,
    validate_password,
    verify_password,
)
from averon_import.services.app_settings import PROCESSING_MODES, AppSettingsService
from averon_import.services.auth import (
    CurrentUser,
    Role,
    auth_config,
    configure_account_repository,
    login_bucket_key,
    login_rate_limiter,
    login_work_guard,
    require_admin,
    require_authenticated,
    require_one_c_history_import,
)
from averon_import.services.export_service import ExcelExportService
from averon_import.services.jobs import (
    DOCUMENT_PROCESSING,
    SOURCING,
    JobAdmissionError,
    JobService,
    stable_fingerprint,
)
from averon_import.services.one_c_history import (
    OneCHistoryActivityConflict,
    OneCHistoryActivityRegistry,
    OneCHistoryImportService,
    OneCHistoryRepository,
)
from averon_import.services.one_c_history.models import (
    ImportMappingRequest,
    PreviewMappingRequest,
    StructurePlanCandidateRequest,
    StructurePlanConfirmationRequest,
)
from averon_import.services.one_c_history.structure_plan import (
    PLAN_MAX_BYTES,
    QWEN_MAX_OUTPUT_TOKENS,
    QWEN_SOCKET_TIMEOUT_SECONDS,
)
from averon_import.services.one_c_history.xlsx_import import OneCImportError
from averon_import.services.manual_tenders import (
    TenderActivityConflict,
    TenderActivityRegistry,
    TenderParseError,
    TenderTemplateService,
    TenderWorkbookParser,
    TenderWorkspaceError,
    TenderWorkspaceRepository,
)
from averon_import.services.manual_tenders.sourcing import (
    TenderSourcingRowAdapter,
    TenderSourcingRunStore,
    canonical_tender_projection,
)
from averon_import.services.manual_tenders.multi_provider_orchestration import (
    MultiProviderOrchestrationCode,
    MultiProviderOrchestrationError,
    capture_multi_provider_tender_snapshot,
    execute_multi_provider_tender_run,
)
from averon_import.services.manual_tenders.multi_provider_public import project_multi_provider_summary
from averon_import.services.sourcing.providers.contracts import ProviderSelection
from averon_import.services.sourcing.providers.execution import ProviderExecutionScope, ProviderRunner
from averon_import.services.manual_tenders.price_export import (
    XLSX_MIME,
    TenderPriceExportRepository,
    TenderPriceResolver,
    TenderXlsxPriceExporter,
    summarize_decisions,
)
from averon_import.services.manual_tenders.history_decisions import (
    TenderHistoryDecisionStore,
    manual_search_candidate,
)
from averon_import.services.manual_tenders.history_projection import bounded_utf8_text
from averon_import.services.manual_tenders.parser import MAX_UPLOAD_BYTES as MAX_MANUAL_TENDER_UPLOAD_BYTES, parse_unit_basis
from averon_import.services.document_mutation import DocumentMutationLocks
from averon_import.services.document_lifecycle import (
    DocumentActivityRegistry,
    DocumentUnavailable,
)
from averon_import.services.ai_first.contracts import AIHumanRowRole, AIDocumentDraft, AIReviewState
from averon_import.services.ai_first.editor_draft import (
    DraftEditError, EditorEdits, consume_editor, current_editor, editor_export_snapshot, export_review,
    review_token, save_editor,
)
from averon_import.services.ai_first.bulk_review import BulkReviewRequest, execute_bulk_review
from averon_import.services.ai_first.local_workflow import (
    AICancellationSignal, AIWorkspaceStore, SyntheticPageAdapter, build_live_qwen_runtime,
)
from averon_import.services.ai_first.pilot_export import (
    MAX_PILOT_EXPORT_PAGES, XLSX_MIME as AI_FIRST_PILOT_XLSX_MIME,
    PilotExportError, build_ai_first_diagnostic_xlsx, build_ai_first_pilot_xlsx, preview_ai_first_pilot_export,
)
from averon_import.services.ai_first.pdf_locator import locate_ai_first_pdf_bbox
from averon_import.services.ai_first.orchestration import (
    CheckpointStore, FitZPageRenderer, OrchestrationConfig, OrchestrationError, PageOrchestrator,
    TokenPricing, inspect_pdf, inspect_pdf_async,
)
from averon_import.services.ai_first.qwen_vision_adapter import QwenVisionQuotaRegistry
from averon_import.services.ai_first.review import (
    AIReviewError, assert_no_open_review_conflicts, assert_review_ready_for_export, confirm_page_complete, new_review_state,
    reconcile_reprocessed_pages, record_row_decision, record_row_role_classification,
    record_structure_change, resolve_review_issue,
)
from averon_import.services.ocr.yandex_vision import YandexVisionProvider
from averon_import.services.pdf_service import PdfService
from averon_import.services.processing_coordinator import (
    ProcessOptions,
    ProcessingCoordinator,
    ProcessingError,
)
from averon_import.services.recognition import RecognitionService
from averon_import.services.review_decisions import (
    CONFIRM_FIELD_ABSENT_DECISION,
    CONFIRM_FIELD_VALUE_DECISION,
    FIELD_DECISION,
    HumanReviewService,
    RELATION_DECISION,
    REJECT_DECISION,
    REVIEW_PROJECTION_VERSION,
    ReviewDecision,
    ReviewDecisionLedgerCorrupt,
    ReviewDecisionStore,
)
from averon_import.services.review_policy import critical_blockers_for_row, refresh_rows
from averon_import.services.secrets import (
    ETM_IPRO_LOGIN,
    ETM_IPRO_PASSWORD,
    LEMANA_B2B_CLIENT_SECRET,
    TSTN_CLIENT_KEY,
    TSTN_CREDENTIALS_CONFIGURED,
    TSTN_SERVICE_IDENTIFIER,
    TSTN_X_SP_SECRET,
    TSTN_X_SP_SECRET_CONFIGURED,
    VSEINSTRUMENTI_BEARER_TOKEN,
    VSEINSTRUMENTI_BEARER_TOKEN_CONFIGURED,
    YANDEX_AI_API_KEY,
    YANDEX_API_KEY,
    YANDEX_SEARCH_API_KEY,
    create_secret_store,
    isolate_secret_environment,
    resolve_secret,
)
from averon_import.services.sourcing.providers.tstn.authorization import TSTN_CREDENTIAL_LOCK
from averon_import.services.sourcing.providers.tstn.models import MAX_TSTN_CREDENTIAL_LENGTH
from averon_import.services.sourcing.providers.vseinstrumenti.client import is_valid_bearer_token, is_valid_region_id
from averon_import.services.support_reports import (
    DuplicateReport,
    IncidentNotFound,
    INCIDENT_KIND_USER_REPORTED,
    REPORT_STATUSES,
    ReportForbidden,
    ReportNotFound,
    SnapshotUnavailable,
    StaleReport,
    SupportRepository,
)
from averon_import.services.sourcing.demo_catalog import (
    DEMO_CATALOG_NOTICE,
    DEMO_CATALOG_SOURCE,
)
from averon_import.services.sourcing.internet_search import (
    InternetSearchLite, StaleWebRun, UnknownWebCard, web_filesystem_path,
)
from averon_import.services.sourcing.internet_search_runtime import (
    internet_search_readiness,
    prepare_internet_search_runtime,
)
from averon_import.services.sourcing.models import ProductIntent, SourcingSourceMode
from averon_import.services.sourcing.runtime import VI_CREDENTIAL_LOCK, create_sourcing_runtime
from averon_import.services.sourcing.product_understanding import build_fallback_intent
from averon_import.services.sourcing.run_history import SourcingRunHistory
from averon_import.services.workspace import WorkspaceService, validate_document_id

# A custom Credential Manager namespace is an isolated pilot boundary. Clear
# inherited credential values before any provider configuration is composed.
isolate_secret_environment()

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parent
logger = logging.getLogger(__name__)

ONE_C_STRUCTURE_PLAN_REQUEST_MAX_BYTES = PLAN_MAX_BYTES + 1024


class OneCStructurePlanBodyLimitRoute(APIRoute):
    """Limit structure-plan HTTP bodies before FastAPI parses their JSON models."""

    def get_route_handler(self):
        original_handler = super().get_route_handler()

        async def bounded_handler(request: Request):
            content_length = request.headers.get("content-length")
            if content_length is not None:
                try:
                    declared_size = int(content_length)
                except ValueError as exc:
                    raise HTTPException(400, detail="Некорректный размер запроса.") from exc
                if declared_size < 0:
                    raise HTTPException(400, detail="Некорректный размер запроса.")
                if declared_size > ONE_C_STRUCTURE_PLAN_REQUEST_MAX_BYTES:
                    raise HTTPException(413, detail="Размер плана интерпретации превышает допустимый предел.")

            original_receive = request._receive
            received_size = 0

            async def bounded_receive():
                nonlocal received_size
                message = await original_receive()
                if message.get("type") == "http.request":
                    received_size += len(message.get("body", b""))
                    if received_size > ONE_C_STRUCTURE_PLAN_REQUEST_MAX_BYTES:
                        raise HTTPException(413, detail="Размер плана интерпретации превышает допустимый предел.")
                return message

            request._receive = bounded_receive
            return await original_handler(request)

        return bounded_handler

# This server-side switch is deliberately independent from credentials and the
# persisted `tstn.enabled` setting. It remains closed unless an operator sets
# the dedicated environment flag for a reviewed deployment.
TSTN_PUBLIC_LIVE_EXECUTION_ENABLED = os.environ.get(
    "AVERON_TSTN_PUBLIC_LIVE_EXECUTION_ENABLED", "",
).strip().casefold() in {"1", "true", "yes"}


def _static_asset_revision(filename: str) -> str:
    return hashlib.sha256((PACKAGE_DIR / "static" / filename).read_bytes()).hexdigest()[:12]


STATIC_ASSET_REVISIONS = {
    "app": _static_asset_revision("app.js"),
    "ai_first": _static_asset_revision("ai_first_ui.js"),
    "styles": _static_asset_revision("styles.css"),
}


def default_data_dir() -> Path:
    configured = os.environ.get("AVERON_DATA_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        root = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        return (root / "Averon Import" / "data").resolve()
    return (PROJECT_DIR / "data").resolve()


DATA_DIR = default_data_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)
auth_repository = LazyAccountRepository(lambda: AccountRepository(DATA_DIR / "auth"))
configure_account_repository(auth_repository)
support_repository = SupportRepository(DATA_DIR / "support")

pdf_service = PdfService()
workspace_service = WorkspaceService(DATA_DIR)
recognition_service = RecognitionService(pdf_service)
export_service = ExcelExportService()
ai_service = AiCorrectionService.from_env()
smart_ai = SmartAIIntegration(service=ai_service)
job_service = JobService(max_workers=1)
app_settings_service = AppSettingsService(DATA_DIR)
one_c_history_repository = OneCHistoryRepository(DATA_DIR)
one_c_history_activity = OneCHistoryActivityRegistry()
one_c_history_service = OneCHistoryImportService(one_c_history_repository, one_c_history_activity)
tender_activity = TenderActivityRegistry()
tender_repository = TenderWorkspaceRepository(DATA_DIR, tender_activity)
tender_sourcing_runs = TenderSourcingRunStore(tender_repository)
tender_history_decisions = TenderHistoryDecisionStore(tender_repository)
tender_price_exports = TenderPriceExportRepository(tender_repository)
tender_price_resolver = TenderPriceResolver()
tender_xlsx_price_exporter = TenderXlsxPriceExporter()
tender_parser = TenderWorkbookParser()
tender_template_service = TenderTemplateService()
secret_store = create_secret_store(DATA_DIR)
yandex_vision_provider = YandexVisionProvider(
    settings_service=app_settings_service,
    secret_store=secret_store,
    cache_dir=DATA_DIR / "ocr_cache",
)

AI_FIRST_UI_ENABLED = os.environ.get("AVERON_AI_FIRST_UI_ENABLED", "").strip().casefold() in {"1", "true", "yes"}
AI_FIRST_FAKE_OCR_ENABLED = AI_FIRST_UI_ENABLED and os.environ.get(
    "AVERON_AI_FIRST_FAKE_OCR", "",
).strip().casefold() in {"1", "true", "yes"}
AI_FIRST_LIVE_ENABLED = AI_FIRST_UI_ENABLED and os.environ.get(
    "AVERON_AI_FIRST_LIVE_ENABLED", "",
).strip().casefold() in {"1", "true", "yes"}
ai_first_quota_registry = QwenVisionQuotaRegistry()
_ai_first_cancel_signals: dict[str, AICancellationSignal] = {}
_ai_first_cancel_lock = threading.RLock()
coordinator = ProcessingCoordinator(
    pdf_service,
    smart_ai=smart_ai,
    settings_service=app_settings_service,
    providers={"cloud": yandex_vision_provider},
)
sourcing_runtime = create_sourcing_runtime(
    DATA_DIR,
    app_settings_service,
    secret_store,
    one_c_history_repository=one_c_history_repository,
)
# Compatibility aliases for endpoints and integrations that historically used
# these module-level objects directly.
sourcing_repository = sourcing_runtime.repository
sourcing_provider = sourcing_runtime.providers["local_catalog"]
demo_store_provider = sourcing_runtime.providers["demo_store_http"]
sourcing_service = sourcing_runtime.service
one_c_history_service.structure_ai_enabled = lambda: app_settings_service.settings.one_c_history.structure_ai_enabled
one_c_history_service.organization_currency_provider = lambda: app_settings_service.settings.one_c_history.currency


def _one_c_structure_ai_provider():
    """Use the configured Yandex adapter contract with a tighter structural-call budget."""
    configured_provider = sourcing_service.ai.ai_service.ensure_provider("yandex")
    return OpenAICompatibleProvider(
        settings=configured_provider.settings,
        # urllib's timeout is a per-socket inactivity timeout, not a hard total deadline.
        timeout_seconds=min(float(configured_provider.timeout_seconds), QWEN_SOCKET_TIMEOUT_SECONDS),
        temperature=0.0,
        max_tokens=QWEN_MAX_OUTPUT_TOKENS,
        max_response_bytes=PLAN_MAX_BYTES,
    )


one_c_history_service.structure_ai_provider_factory = _one_c_structure_ai_provider
human_review_service = HumanReviewService()
document_mutation_locks = DocumentMutationLocks()
document_activity_registry = DocumentActivityRegistry()
_sourcing_runtime_lock = threading.RLock()


class _AIFirstJobFailure(RuntimeError):
    """Safe job error that preserves the diagnostic code through JobService."""

    def __init__(self, code: str):
        super().__init__("AI-first обработка не завершена")
        self.code = code


def _assert_ai_first_document_access(document_id: str, user: CurrentUser) -> None:
    """Protect AI-first documents in session mode, retaining legacy shared OCR."""
    if ((auth_config().mode != "session" and not _durable_path_active())
            or not isinstance(user, CurrentUser) or user.role is Role.ADMIN):
        return
    try:
        workspace = workspace_service.get(document_id)
        if not (workspace.root / "ai_first").exists():
            return
        store = AIWorkspaceStore(workspace.root)
        access = store.read("access.json")
        if access is not None:
            allowed = {access.get("owner_id"), *access.get("legacy_reviewer_ids", [])}
        else:
            # Read existing server-authored provenance without claiming another
            # reviewer's workspace or rewriting legacy saved decisions.
            review = store.read("review.json") or {}
            allowed = {event.get("reviewer_id") for event in review.get("history", [])}
            if _durable_runtime_enabled():
                metadata = workspace_service.read_json(workspace.metadata_path, default={})
                allowed.add(metadata.get("uploaded_by_user_id"))
        if _job_owner_id(user) not in allowed:
            raise HTTPException(404, "Документ не найден")
    except FileNotFoundError:
        raise HTTPException(404, "Документ не найден") from None


def require_document_activity(document_id: str, user: CurrentUser = Depends(require_authenticated)):
    try:
        _assert_ai_first_document_access(document_id, user)
        with document_activity_registry.lease(document_id):
            yield
    except DocumentUnavailable as exc:
        raise HTTPException(404, "Документ не найден") from exc


def _job_owner_id(user: CurrentUser | None) -> str:
    """Return an owner key from the authenticated server-side identity."""
    if not isinstance(user, CurrentUser):
        return "__internal__"
    return str(user.user_id or user.username.casefold())


def _job_admission_http_error(exc: JobAdmissionError) -> HTTPException:
    return HTTPException(
        409,
        detail={"code": exc.code, "message": exc.message},
    )


def _submit_document_job(
    document_id: str,
    run,
    *,
    lane: str = DOCUMENT_PROCESSING,
    owner_id: str = "__internal__",
    kind: str = "document_operation",
    dedupe_key: str | None = None,
    release_callbacks=(),
    on_finished=None,
):
    """Transfer a lifecycle lease to the coordinator for its full job lifetime."""
    try:
        release = document_activity_registry.acquire(document_id)
    except DocumentUnavailable as exc:
        raise HTTPException(404, "Документ не найден") from exc
    callbacks = [release, *release_callbacks]
    try:
        return job_service.submit(
            run,
            lane=lane,
            kind=kind,
            owner_id=owner_id,
            document_id=document_id,
            dedupe_key=dedupe_key,
            release_callbacks=callbacks,
            **({"on_finished": on_finished} if on_finished is not None else {}),
        )
    except JobAdmissionError as exc:
        raise _job_admission_http_error(exc) from exc
    except Exception:
        for callback in callbacks:
            callback()
        raise


def document_file_response(document_id: str, path: Path, **kwargs) -> FileResponse:
    """Keep a workspace leased until its file response has finished sending."""
    try:
        release = document_activity_registry.acquire(document_id)
    except DocumentUnavailable as exc:
        raise HTTPException(404, "Документ не найден") from exc
    try:
        return FileResponse(path, background=BackgroundTask(release), **kwargs)
    except Exception:
        release()
        raise


def _result_revision(result: dict[str, Any] | None) -> int:
    try:
        return max(0, int((result or {}).get("revision", 0)))
    except (TypeError, ValueError):
        return 0


def _review_projection_current(result: dict[str, Any], ledger_revision: int) -> bool:
    if result.get("review_projection_version") != REVIEW_PROJECTION_VERSION:
        return False
    try:
        current = int(result.get("review_ledger_revision", -1))
    except (TypeError, ValueError):
        return False
    return current == ledger_revision


def _reconcile_review_projection_locked(
    workspace,
    result: dict[str, Any],
    *,
    ledger_snapshot: tuple[list[ReviewDecision], int] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Recover a result only when its persisted ledger revision is stale.

    Callers must own the document mutation lock. The small revision marker
    keeps the steady-state path from parsing or replaying the complete ledger.
    """
    if ledger_snapshot is None:
        store = ReviewDecisionStore(workspace.review_decisions_path)
        ledger_revision = store.load_revision()
        if _review_projection_current(result, ledger_revision):
            return result, False
        decisions, ledger_revision = store.load_snapshot()
    else:
        decisions, ledger_revision = ledger_snapshot
    if _review_projection_current(result, ledger_revision):
        return result, False
    updated = human_review_service.apply_saved_decisions(
        result,
        decisions,
        _source_fingerprint(workspace),
    )
    updated["review_ledger_revision"] = ledger_revision
    updated["revision"] = _result_revision(result) + 1
    workspace_service.write_json(workspace.result_path, updated)
    return updated, True


def _source_fingerprint(workspace) -> str:
    return workspace_service.source_fingerprint(
        workspace, human_review_service.document_fingerprint
    )


def _public_document_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in metadata.items() if key not in {"source_sha256", "uploaded_by_user_id"}}


def _rebuild_sourcing_runtime() -> None:
    """Rebind sourcing dependencies after settings or secret changes."""

    global demo_store_provider, sourcing_provider, sourcing_repository, sourcing_runtime, sourcing_service
    rebuilt = create_sourcing_runtime(
        DATA_DIR,
        app_settings_service,
        secret_store,
        one_c_history_repository=one_c_history_repository,
    )
    with _sourcing_runtime_lock:
        sourcing_runtime = rebuilt
        sourcing_repository = rebuilt.repository
        sourcing_provider = rebuilt.providers["local_catalog"]
        demo_store_provider = rebuilt.providers["demo_store_http"]
        sourcing_service = rebuilt.service
    _rebuild_internet_search_runtime()


def _durable_runtime_enabled() -> bool:
    """The durable AI-first path is opt-in and remains off by default."""
    return os.environ.get("AVERON_AI_FIRST_DURABLE_RUNTIME", "").strip() == "1"


def _durable_owner_is_admin(_tenant_id: str, owner_id: str) -> bool:
    try:
        if auth_config().mode == "session":
            row = _account_repository_call("get_user", owner_id)
            return bool(row and row.get("enabled") and row.get("role") == Role.ADMIN.value)
        config = auth_config()
        normalized = owner_id.casefold()
        return normalized in config.admin_users or normalized == config.dev_user.casefold()
    except Exception:
        return False


@asynccontextmanager
async def _ai_first_lifespan(application):
    runtime = None
    if _durable_runtime_enabled():
        if not AI_FIRST_UI_ENABLED or not AI_FIRST_LIVE_ENABLED:
            raise RuntimeError("durable_ai_first_requires_live_qwen_enabled")
        from averon_import.services.ai_first.durable_runtime import DurableAIFirstRuntime

        runtime = await DurableAIFirstRuntime.open(
            workspace_service=workspace_service,
            settings_supplier=lambda: app_settings_service.settings.yandex,
            secret_store=secret_store,
            document_lease=document_activity_registry.acquire,
            is_admin=_durable_owner_is_admin,
            on_report=lambda document_id, store, report, progress, projection: _publish_ai_first_report(
                document_id, store, report, progress=progress, projection=projection),
            environ=dict(os.environ),
        )
    application.state.ai_first_durable_runtime = runtime
    try:
        yield
    finally:
        if runtime is not None:
            # Keep the dispatcher owner lease, heartbeat and transport alive
            # until every gated worker has settled. Its HTTP client has bounded
            # request/total timeouts; each wait only controls log cadence.
            while True:
                drained = await runtime.close(grace_s=30.0)
                if drained["drained"]:
                    break
                logger.warning("durable AI-first shutdown is waiting for %s active page(s)",
                               drained["outstanding"])


def _active_durable_runtime():
    return getattr(getattr(app, "state", None), "ai_first_durable_runtime", None)


def _durable_path_active() -> bool:
    return _durable_runtime_enabled() or _active_durable_runtime() is not None

app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=_ai_first_lifespan,
)
app.mount("/static", StaticFiles(directory=PACKAGE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=PACKAGE_DIR / "templates")


# Internet Search Lite requires both a local setting and a server-owned gate.
app.state.internet_search_enabled = False
app.state.internet_search = None
app.state.internet_search_readiness = {"status": "server_gate_off", "runtime_available": False}


def _internet_search_readiness_payload() -> dict[str, Any]:
    state = internet_search_readiness(
        app_settings_service.settings,
        secret_store,
        server_gate_enabled=os.environ.get("AVERON_INTERNET_SEARCH_SERVER_ENABLED", "").strip() == "1",
        runtime_available=_internet_search_runtime() is not None,
    )
    return state.public()


def _rebuild_internet_search_runtime() -> None:
    """Compose optional transports only after all fail-closed gates pass."""

    runtime, readiness = prepare_internet_search_runtime(
        app_settings_service.settings,
        secret_store,
        DATA_DIR,
        workspace_service.write_json,
        server_gate_enabled=os.environ.get("AVERON_INTERNET_SEARCH_SERVER_ENABLED", "").strip() == "1",
        offline_understanding=lambda row, _baseline: sourcing_service.cached_understanding_row_result(row),
        execution_enabled=lambda: (
            app_settings_service.settings.sourcing.internet_search.enabled is True
            and os.environ.get("AVERON_INTERNET_SEARCH_SERVER_ENABLED", "").strip() == "1"
        ),
    )
    app.state.internet_search = runtime
    app.state.internet_search_enabled = runtime is not None
    app.state.internet_search_readiness = readiness.public()


_rebuild_internet_search_runtime()


def _internet_search_runtime() -> InternetSearchLite | None:
    runtime = app.state.internet_search
    if app.state.internet_search_enabled is True and isinstance(runtime, InternetSearchLite):
        return runtime
    return None


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "app_name": APP_NAME,
            "version": APP_VERSION,
            "developer": DEVELOPER,
            "asset_revisions": STATIC_ASSET_REVISIONS,
            "internet_search_available": _internet_search_runtime() is not None,
        },
    )


@app.get("/api/health", dependencies=[Depends(require_authenticated)])
def health():
    return {
        "app": APP_NAME,
        "version": __version__,
        "ocr": coordinator.ocr_health(),
        "cloud_ocr": yandex_vision_provider.health(),
        "ai": ai_service.health(),
        "sourcing": sourcing_service.health(),
    }


@app.get("/api/admin/health", dependencies=[Depends(require_admin)])
def admin_health():
    payload = health()
    payload["data_dir"] = str(DATA_DIR)
    runtime = _active_durable_runtime()
    scheduler_task = getattr(runtime, "_serve_task", None) if runtime is not None else None
    scheduler_active = bool(
        runtime is not None
        and scheduler_task is not None
        and not scheduler_task.done()
        and not runtime.scheduler.stopping.is_set()
    )
    fatal_code = getattr(runtime, "_fatal", None) if runtime is not None else None
    closing = bool(getattr(runtime, "_closing", False)) if runtime is not None else False
    closed = bool(getattr(runtime, "_closed", False)) if runtime is not None else False
    payload["durable_ai_first"] = {
        "enabled": _durable_runtime_enabled(),
        "active": runtime is not None and not closed,
        "scheduler_active": scheduler_active,
        "admission_open": bool(
            runtime is not None
            and runtime.dispatcher._admission_open
            and scheduler_active
            and fatal_code is None
            and not closing
            and not closed
        ),
        "fatal_code": fatal_code,
    }
    payload["settings"] = {
        "warnings": app_settings_service.warnings_snapshot(),
        "secret_backend": secret_store.backend_name,
        "secret_insecure": secret_store.is_insecure,
    }
    payload["internet_search"] = _internet_search_readiness_payload()
    return payload


def _one_c_history_owner_key(user: CurrentUser) -> str:
    if user.user_id:
        return f"id:{user.user_id[:128]}"
    return f"username:{normalize_username(user.username)[:128]}"


def _one_c_history_actor(user: CurrentUser) -> dict[str, str | None]:
    return {"user_id": user.user_id, "username": user.username, "role": user.role.value}


def _one_c_history_status(*, include_audit: bool) -> dict[str, Any]:
    payload = one_c_history_repository.public_status(include_audit=include_audit)
    payload["activity"] = one_c_history_activity.status()
    return payload


def _one_c_history_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, OneCHistoryActivityConflict):
        return HTTPException(status_code=409, detail={
            "code": exc.code,
            "message": exc.message,
            "active_sourcing_count": exc.active_sourcing_count,
        })
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, OneCImportError):
        return HTTPException(status_code=400, detail=str(exc))
    raise exc


@app.get("/api/admin/one-c-history", dependencies=[Depends(require_admin)])
def get_one_c_history_status(_admin: CurrentUser = Depends(require_admin)):
    return _one_c_history_status(include_audit=True)


@app.get("/api/one-c-history")
def get_capability_one_c_history_status(user: CurrentUser = Depends(require_one_c_history_import)):
    return _one_c_history_status(include_audit=user.capabilities["settings"])


def _tender_owner_key(user: CurrentUser) -> str:
    if user.user_id:
        return f"id:{user.user_id[:128]}"
    return f"username:{normalize_username(user.username)[:128]}"


def _tender_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, (TenderWorkspaceError, TenderParseError)):
        return HTTPException(
            status_code=getattr(exc, "status_code", 400),
            detail={"code": getattr(exc, "code", "TENDER_XLSX_INVALID"), "message": str(exc)},
        )
    if isinstance(exc, TenderActivityConflict):
        return HTTPException(status_code=409, detail={"code": "TENDER_WORKSPACE_BUSY", "message": str(exc)})
    raise exc


def _submit_tender_parse_job(preview_id: str, owner_id: str, *, mapping: dict[str, int | None] | None = None, selected_sheet: str | None = None, selected_header_row: int | None = None):
    repository = tender_repository
    parser = tender_parser
    activity = tender_activity
    try:
        lease = activity.acquire(preview_id)
    except TenderActivityConflict as exc:
        raise _tender_http_error(exc) from exc

    def run(progress):
        try:
            path, metadata = repository.preview_path(preview_id, owner_id)
            repository.update_preview(preview_id, owner_id, status="analyzing", error=None)
            progress(0, 1, "Проверяем структуру книги")
            analysis = parser.parse(path, tender_id=preview_id, mapping_override=mapping, selected_sheet=selected_sheet, selected_header_row=selected_header_row)
            repository.update_preview(
                preview_id, owner_id, status="ready", parser_version=analysis["parser_version"],
                mapping=analysis["mapping"], analysis=analysis, error=None,
            )
            progress(1, 1, "Проверка завершена")
            return {"preview_id": preview_id, "status": "ready"}
        except Exception as exc:
            message = str(exc) if isinstance(exc, (TenderParseError, TenderWorkspaceError)) else "Не удалось безопасно проанализировать XLSX. Загрузите файл повторно или проверьте его структуру."
            try:
                repository.update_preview(preview_id, owner_id, status="failed", error=message)
            except Exception:
                pass
            if isinstance(exc, (TenderParseError, TenderWorkspaceError)):
                raise
            raise TenderParseError(message, "TENDER_PARSE_FAILED") from exc

    try:
        return job_service.submit(
            run,
            lane=DOCUMENT_PROCESSING,
            kind="manual_tender_xlsx_preview",
            owner_id=owner_id,
            document_id=preview_id,
            dedupe_key=stable_fingerprint({
                "owner": owner_id, "preview": preview_id, "mapping": mapping,
                "sheet": selected_sheet, "header_row": selected_header_row,
            }),
            release_callbacks=[lease.release],
        )
    except JobAdmissionError as exc:
        lease.release()
        raise _job_admission_http_error(exc) from exc
    except Exception:
        lease.release()
        raise


class TenderMappingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sheet_name: str
    header_row: StrictInt = Field(ge=1, le=50)
    mapping: dict[str, StrictInt | None]


@app.get("/api/manual-tenders/template", dependencies=[Depends(require_authenticated)])
def download_manual_tender_template():
    filename = "Averon_Шаблон_тендера_v1.xlsx"
    return Response(
        content=tender_template_service.bytes(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''Averon_%D0%A8%D0%B0%D0%B1%D0%BB%D0%BE%D0%BD_%D1%82%D0%B5%D0%BD%D0%B4%D0%B5%D1%80%D0%B0_v1.xlsx"},
    )


@app.post("/api/manual-tenders/previews", status_code=202, dependencies=[Depends(require_authenticated)])
async def create_manual_tender_preview(file: UploadFile = File(...), user: CurrentUser = Depends(require_authenticated)):
    filename = file.filename or "tender.xlsx"
    payload = bytearray()
    digest = hashlib.sha256()
    while chunk := await file.read(64 * 1024):
        payload.extend(chunk)
        if len(payload) > MAX_MANUAL_TENDER_UPLOAD_BYTES:
            raise HTTPException(413, detail={"code": "TENDER_UPLOAD_TOO_LARGE", "message": "Размер XLSX превышает 5 МиБ."})
        digest.update(chunk)
    if not payload:
        raise HTTPException(400, detail={"code": "TENDER_XLSX_EMPTY", "message": "Файл XLSX пуст."})
    owner_id = _tender_owner_key(user)
    existing = tender_repository.find_preview_by_hash(owner_id, digest.hexdigest())
    if existing:
        return {"preview_id": existing["preview_id"], "status": existing["status"], "job_id": None, "deduplicated": True}
    metadata = None
    try:
        metadata = tender_repository.reserve_preview(owner_id, filename, len(payload), digest.hexdigest())
        if metadata.get("deduplicated"):
            return {"preview_id": metadata["preview_id"], "status": metadata["status"], "job_id": None, "deduplicated": True}
        tender_repository.write_preview_source(metadata["preview_id"], bytes(payload))
        job = _submit_tender_parse_job(metadata["preview_id"], owner_id)
        return {"preview_id": metadata["preview_id"], "status": "queued", "job_id": job.id, "deduplicated": False}
    except Exception as exc:
        try:
            if metadata is not None and not metadata.get("deduplicated"):
                tender_repository.update_preview(metadata["preview_id"], owner_id, status="failed", error="Не удалось поставить файл в очередь. Повторите загрузку.")
        except Exception:
            pass
        if isinstance(exc, HTTPException):
            raise
        raise _tender_http_error(exc) from exc


@app.get("/api/manual-tenders/previews/{preview_id}", dependencies=[Depends(require_authenticated)])
def get_manual_tender_preview(preview_id: str, user: CurrentUser = Depends(require_authenticated)):
    try:
        lease = tender_activity.acquire(preview_id)
        try:
            return tender_repository.public_preview(preview_id, _tender_owner_key(user))
        finally:
            lease.release()
    except Exception as exc:
        raise _tender_http_error(exc) from exc


@app.post("/api/manual-tenders/previews/{preview_id}/mapping", status_code=202, dependencies=[Depends(require_authenticated)])
def map_manual_tender_preview(preview_id: str, request: TenderMappingBody, user: CurrentUser = Depends(require_authenticated)):
    owner_id = _tender_owner_key(user)
    try:
        request_lease = tender_activity.acquire(preview_id)
    except Exception as exc:
        raise _tender_http_error(exc) from exc
    try:
        _, metadata = tender_repository.preview_path(preview_id, owner_id)
        analysis = metadata.get("analysis") or {}
        if not analysis or analysis.get("official_template"):
            raise TenderWorkspaceError("Для официального шаблона сопоставление не требуется.", 409, "TENDER_MAPPING_NOT_ALLOWED")
        candidate = next((
            item for item in analysis.get("header_candidates", [])
            if item.get("sheet_name") == request.sheet_name and item.get("header_row") == request.header_row
        ), None)
        if candidate is None:
            raise TenderWorkspaceError("Лист или строка заголовка изменились. Загрузите файл повторно для новой проверки.", 409, "TENDER_MAPPING_SCOPE_CHANGED")
        tender_parser.validate_mapping_override(request.mapping, candidate.get("headers", []))
        previous_status = metadata.get("status", "ready")
        tender_repository.update_preview(preview_id, owner_id, status="queued", error=None)
        try:
            job = _submit_tender_parse_job(preview_id, owner_id, mapping=request.mapping, selected_sheet=request.sheet_name, selected_header_row=request.header_row)
        except HTTPException as exc:
            tender_repository.update_preview(preview_id, owner_id, status=previous_status, error=None)
            raise exc
        return {"preview_id": preview_id, "status": "queued", "job_id": job.id}
    except Exception as exc:
        raise _tender_http_error(exc) from exc
    finally:
        request_lease.release()


@app.post("/api/manual-tenders/previews/{preview_id}/confirm", status_code=201, dependencies=[Depends(require_authenticated)])
def confirm_manual_tender_preview(preview_id: str, user: CurrentUser = Depends(require_authenticated)):
    try:
        lease = tender_activity.acquire(preview_id)
        try:
            return tender_repository.confirm(preview_id, _tender_owner_key(user))
        finally:
            lease.release()
    except Exception as exc:
        raise _tender_http_error(exc) from exc


@app.get("/api/manual-tenders", dependencies=[Depends(require_authenticated)])
def list_manual_tenders(
    limit: int = Query(default=10, ge=1, le=20),
    user: CurrentUser = Depends(require_authenticated),
):
    try:
        return tender_repository.list_public_workspaces(_tender_owner_key(user), limit=limit)
    except Exception as exc:
        raise _tender_http_error(exc) from exc


@app.get("/api/manual-tenders/{tender_id}", dependencies=[Depends(require_authenticated)])
def get_manual_tender(tender_id: str, user: CurrentUser = Depends(require_authenticated)):
    try:
        lease = tender_activity.acquire(tender_id)
        try:
            return tender_repository.public_workspace(tender_id, _tender_owner_key(user))
        finally:
            lease.release()
    except Exception as exc:
        raise _tender_http_error(exc) from exc


@app.delete("/api/manual-tenders/{tender_id}", dependencies=[Depends(require_authenticated)])
def delete_manual_tender(tender_id: str, user: CurrentUser = Depends(require_authenticated)):
    try:
        tender_repository.delete(tender_id, _tender_owner_key(user))
        return {"deleted": True}
    except Exception as exc:
        raise _tender_http_error(exc) from exc


@app.post("/api/admin/one-c-history/previews", dependencies=[Depends(require_admin)])
@app.post("/api/one-c-history/previews")
async def create_one_c_history_preview(
    file: UploadFile = File(...),
    profile_id: str | None = Form(default=None),
    user: CurrentUser = Depends(require_one_c_history_import),
):
    try:
        return await one_c_history_service.create_preview(
            file, profile_id=profile_id, owner_key=_one_c_history_owner_key(user),
        )
    except Exception as exc:
        raise _one_c_history_http_error(exc) from exc


@app.post("/api/admin/one-c-history/previews/{preview_id}/mapping", dependencies=[Depends(require_admin)])
@app.post("/api/one-c-history/previews/{preview_id}/mapping")
async def analyze_one_c_history_preview(
    preview_id: str,
    request: PreviewMappingRequest,
    user: CurrentUser = Depends(require_one_c_history_import),
):
    try:
        return await one_c_history_service.analyze_preview(
            preview_id, request, owner_key=_one_c_history_owner_key(user),
        )
    except Exception as exc:
        raise _one_c_history_http_error(exc) from exc


@app.get("/api/admin/one-c-history/previews/{preview_id}/sheets/{sheet_name}", dependencies=[Depends(require_admin)])
@app.get("/api/one-c-history/previews/{preview_id}/sheets/{sheet_name}")
async def inspect_one_c_history_sheet(
    preview_id: str,
    sheet_name: str,
    header_row: int | None = Query(default=None, ge=1, le=50),
    group_header_row: int | None = Query(default=None, ge=1, le=50),
    event_header_row: int | None = Query(default=None, ge=1, le=50),
    user: CurrentUser = Depends(require_one_c_history_import),
):
    try:
        return await one_c_history_service.inspect_preview_sheet(
            preview_id, sheet_name, header_row,
            group_header_row=group_header_row,
            event_header_row=event_header_row,
            owner_key=_one_c_history_owner_key(user),
        )
    except Exception as exc:
        raise _one_c_history_http_error(exc) from exc


async def inspect_one_c_history_structure_plan(
    preview_id: str,
    request: StructurePlanCandidateRequest,
    user: CurrentUser = Depends(require_one_c_history_import),
):
    try:
        return await one_c_history_service.inspect_structure_plan_candidate(
            preview_id,
            request,
            owner_key=_one_c_history_owner_key(user),
            actor=_one_c_history_actor(user),
            can_import_history=user.capabilities["one_c_history_import"],
        )
    except Exception as exc:
        raise _one_c_history_http_error(exc) from exc


async def analyze_one_c_history_structure_with_qwen(
    preview_id: str,
    request: Request,
    user: CurrentUser = Depends(require_one_c_history_import),
):
    try:
        await request.body()
        return await one_c_history_service.analyze_structure_with_ai(
            preview_id,
            owner_key=_one_c_history_owner_key(user),
            actor=_one_c_history_actor(user),
            can_import_history=user.capabilities["one_c_history_import"],
        )
    except Exception as exc:
        raise _one_c_history_http_error(exc) from exc


async def confirm_one_c_history_structure_plan(
    preview_id: str,
    request: StructurePlanConfirmationRequest,
    user: CurrentUser = Depends(require_one_c_history_import),
):
    try:
        return await one_c_history_service.confirm_structure_plan(
            preview_id,
            request,
            owner_key=_one_c_history_owner_key(user),
            actor=_one_c_history_actor(user),
            can_import_history=user.capabilities["one_c_history_import"],
        )
    except Exception as exc:
        raise _one_c_history_http_error(exc) from exc


app.router.add_api_route(
    "/api/one-c-history/previews/{preview_id}/structure-plan/qwen",
    analyze_one_c_history_structure_with_qwen,
    methods=["POST"],
    route_class_override=OneCStructurePlanBodyLimitRoute,
)
app.router.add_api_route(
    "/api/admin/one-c-history/previews/{preview_id}/structure-plan/qwen",
    analyze_one_c_history_structure_with_qwen,
    methods=["POST"],
    dependencies=[Depends(require_admin)],
    route_class_override=OneCStructurePlanBodyLimitRoute,
)
app.router.add_api_route(
    "/api/one-c-history/previews/{preview_id}/structure-plan",
    inspect_one_c_history_structure_plan,
    methods=["POST"],
    route_class_override=OneCStructurePlanBodyLimitRoute,
)
app.router.add_api_route(
    "/api/admin/one-c-history/previews/{preview_id}/structure-plan",
    inspect_one_c_history_structure_plan,
    methods=["POST"],
    dependencies=[Depends(require_admin)],
    route_class_override=OneCStructurePlanBodyLimitRoute,
)
app.router.add_api_route(
    "/api/one-c-history/previews/{preview_id}/structure-plan/confirm",
    confirm_one_c_history_structure_plan,
    methods=["POST"],
    route_class_override=OneCStructurePlanBodyLimitRoute,
)
app.router.add_api_route(
    "/api/admin/one-c-history/previews/{preview_id}/structure-plan/confirm",
    confirm_one_c_history_structure_plan,
    methods=["POST"],
    dependencies=[Depends(require_admin)],
    route_class_override=OneCStructurePlanBodyLimitRoute,
)


@app.post("/api/admin/one-c-history/imports", dependencies=[Depends(require_admin)])
@app.post("/api/one-c-history/imports")
async def confirm_one_c_history_import(
    request: ImportMappingRequest,
    user: CurrentUser = Depends(require_one_c_history_import),
):
    try:
        return await one_c_history_service.import_confirmed(
            request,
            owner_key=_one_c_history_owner_key(user),
            actor=_one_c_history_actor(user),
            can_manage_profiles=user.capabilities["settings"],
            can_import_history=user.capabilities["one_c_history_import"],
        )
    except Exception as exc:
        raise _one_c_history_http_error(exc) from exc


@app.delete("/api/admin/one-c-history/profiles/{profile_id}", dependencies=[Depends(require_admin)])
def delete_one_c_history_profile(profile_id: str):
    if not one_c_history_repository.delete_profile(profile_id):
        raise HTTPException(status_code=404, detail="Профиль импорта не найден.")
    return {"deleted": True}


@app.get("/api/me")
def me(user: CurrentUser = Depends(require_authenticated)):
    return {**user.public(), "auth_mode": auth_config().mode}


def _auth_json_error(status_code: int, code: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code})


async def _auth_json_object(request: Request, *, allowed: set[str], required: set[str]) -> dict[str, Any]:
    """Read small auth payloads without reflecting submitted secrets in errors."""

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 8192:
            raise _auth_json_error(400, "INVALID_REQUEST")
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise _auth_json_error(400, "INVALID_REQUEST") from None
    if not isinstance(payload, dict) or set(payload) - allowed or required - set(payload):
        raise _auth_json_error(400, "INVALID_REQUEST")
    return payload


def _account_repository_call(method_name: str, *args: Any, **kwargs: Any) -> Any:
    """Resolve the lazy repository and execute its operation in the caller's worker."""

    return getattr(auth_repository, method_name)(*args, **kwargs)


def _password_value(payload: dict[str, Any]) -> str:
    value = payload.get("password")
    if not isinstance(value, str):
        raise _auth_json_error(422, "INVALID_PASSWORD")
    try:
        validate_password(value)
    except ValueError:
        raise _auth_json_error(422, "INVALID_PASSWORD") from None
    return value


def _set_auth_cookies(response: Response, session: dict[str, str]) -> None:
    max_age = DEFAULT_SESSION_TTL_SECONDS
    response.set_cookie(
        "averon_session",
        session["token"],
        max_age=max_age,
        httponly=True,
        secure=True,
        samesite="strict",
        path="/",
    )
    response.set_cookie(
        "averon_csrf",
        session["csrf_token"],
        max_age=max_age,
        httponly=False,
        secure=True,
        samesite="strict",
        path="/",
    )


def _clear_auth_cookies(response: Response) -> None:
    for name, http_only in (("averon_session", True), ("averon_csrf", False)):
        response.set_cookie(
            name,
            "",
            max_age=0,
            httponly=http_only,
            secure=True,
            samesite="strict",
            path="/",
            expires=0,
        )


@app.post("/api/auth/login")
async def login(request: Request):
    if auth_config().mode != "session":
        raise HTTPException(status_code=404, detail="Not found")
    payload = await _auth_json_object(request, allowed={"username", "password"}, required={"username", "password"})
    username = payload["username"]
    password = payload["password"]
    bucket = login_bucket_key(username)
    retry_after = login_rate_limiter.retry_after(bucket)
    generic_error = {"detail": "Неверный логин или пароль"}
    if retry_after:
        return JSONResponse(generic_error, status_code=429, headers={"Retry-After": str(retry_after)})
    if not login_work_guard.try_acquire():
        return JSONResponse(generic_error, status_code=429, headers={"Retry-After": "1"})
    try:
        result = await run_in_threadpool(_authenticate_and_create_session, username, password)
    except Exception as exc:
        logger.exception("Account login operation failed")
        raise HTTPException(status_code=503, detail="Сервис аутентификации временно недоступен") from exc
    finally:
        login_work_guard.release()
    if result is None:
        login_rate_limiter.failed(bucket)
        return JSONResponse(generic_error, status_code=401)
    login_rate_limiter.succeeded(bucket)
    public_user, session = result
    response = JSONResponse({"user": public_user})
    _set_auth_cookies(response, session)
    return response


def _authenticate_and_create_session(username: object, password: object) -> tuple[dict[str, Any], dict[str, str]] | None:
    user = auth_repository.get_auth_user(username) if isinstance(username, str) else None
    if isinstance(password, str) and len(password) <= 128:
        if user is None:
            dummy_password_verification(password)
            password_matches = False
        else:
            password_matches = verify_password(password, user["password_hash"])
    else:
        dummy_password_verification(password if isinstance(password, str) else "")
        password_matches = False

    if user is None or not bool(user["enabled"]) or not password_matches:
        return None
    try:
        session = auth_repository.create_session(user["user_id"])
    except AccountDisabled:
        return None
    public_user = CurrentUser(
        username=user["username"], role=Role(user["role"]), user_id=user["user_id"]
    ).public()
    return public_user, session


@app.post("/api/auth/logout", status_code=204)
def logout(request: Request, _user: CurrentUser = Depends(require_authenticated)):
    if auth_config().mode == "session":
        try:
            auth_repository.delete_session(request.cookies.get("averon_session", ""))
        except Exception as exc:
            logger.exception("Could not invalidate account session")
            raise HTTPException(status_code=503, detail="Сервис аутентификации временно недоступен") from exc
    response = Response(status_code=204)
    _clear_auth_cookies(response)
    return response


@app.get("/api/admin/users", dependencies=[Depends(require_admin)])
def list_account_users(
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
):
    try:
        users = auth_repository.list_users(limit=limit, offset=offset)
    except Exception as exc:
        logger.exception("Could not list app-owned accounts")
        raise HTTPException(status_code=503, detail="Сервис аутентификации временно недоступен") from exc
    return {"users": users, "limit": limit, "offset": offset}


@app.post("/api/admin/users", status_code=201)
async def create_account_user(request: Request, _admin: CurrentUser = Depends(require_admin)):
    payload = await _auth_json_object(request, allowed={"username", "password"}, required={"username", "password"})
    username = payload["username"]
    password = _password_value(payload)
    if not isinstance(username, str):
        raise _auth_json_error(422, "INVALID_USERNAME")
    try:
        user = await run_in_threadpool(_account_repository_call, "create_user", username, password, role="user")
    except DuplicateUsername:
        raise _auth_json_error(409, "USERNAME_EXISTS") from None
    except ValueError:
        raise _auth_json_error(422, "INVALID_USERNAME") from None
    except Exception as exc:
        logger.exception("Could not create app-owned account")
        raise HTTPException(status_code=503, detail="Сервис аутентификации временно недоступен") from exc
    return {"user": user}


async def _is_current_account(target_user_id: str, current_user: CurrentUser) -> bool:
    if current_user.user_id is not None:
        return current_user.user_id == target_user_id
    try:
        target = await run_in_threadpool(_account_repository_call, "get_user", target_user_id)
    except Exception as exc:
        logger.exception("Could not resolve account for self-protection check")
        raise HTTPException(status_code=503, detail="Сервис аутентификации временно недоступен") from exc
    if target is None:
        return False
    try:
        return normalize_username(target["username"]) == normalize_username(current_user.username)
    except ValueError:
        return False


def _version_value(payload: dict[str, Any]) -> int:
    value = payload.get("version")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _auth_json_error(422, "INVALID_VERSION")
    return value


@app.patch("/api/admin/users/{user_id}")
async def update_account_user(user_id: str, request: Request, admin: CurrentUser = Depends(require_admin)):
    payload = await _auth_json_object(request, allowed={"enabled", "version"}, required={"enabled", "version"})
    if not isinstance(payload["enabled"], bool):
        raise _auth_json_error(422, "INVALID_ENABLED")
    version = _version_value(payload)
    if not payload["enabled"] and await _is_current_account(user_id, admin):
        raise _auth_json_error(409, "SELF_PROTECTION")
    try:
        user = await run_in_threadpool(
            _account_repository_call,
            "update_enabled",
            user_id,
            enabled=payload["enabled"],
            version=version,
        )
    except UserNotFound:
        raise _auth_json_error(404, "USER_NOT_FOUND") from None
    except StaleUserVersion:
        raise _auth_json_error(409, "STALE_USER_VERSION") from None
    except AdminAccountProtected:
        raise _auth_json_error(409, "ADMIN_ACCOUNT_PROTECTED") from None
    except Exception as exc:
        logger.exception("Could not update app-owned account")
        raise HTTPException(status_code=503, detail="Сервис аутентификации временно недоступен") from exc
    return {"user": user}


@app.post("/api/admin/users/{user_id}/reset-password")
async def reset_account_password(user_id: str, request: Request, admin: CurrentUser = Depends(require_admin)):
    payload = await _auth_json_object(request, allowed={"password", "version"}, required={"password", "version"})
    password = _password_value(payload)
    version = _version_value(payload)
    if await _is_current_account(user_id, admin):
        raise _auth_json_error(409, "SELF_PROTECTION")
    try:
        user = await run_in_threadpool(
            _account_repository_call,
            "reset_password",
            user_id,
            password,
            version=version,
        )
    except UserNotFound:
        raise _auth_json_error(404, "USER_NOT_FOUND") from None
    except StaleUserVersion:
        raise _auth_json_error(409, "STALE_USER_VERSION") from None
    except AdminAccountProtected:
        raise _auth_json_error(409, "ADMIN_ACCOUNT_PROTECTED") from None
    except Exception as exc:
        logger.exception("Could not reset app-owned account password")
        raise HTTPException(status_code=503, detail="Сервис аутентификации временно недоступен") from exc
    return {"user": user}


@app.delete("/api/admin/users/{user_id}")
async def delete_account_user(user_id: str, request: Request, admin: CurrentUser = Depends(require_admin)):
    payload = await _auth_json_object(request, allowed={"version"}, required={"version"})
    version = _version_value(payload)
    if await _is_current_account(user_id, admin):
        raise _auth_json_error(409, "SELF_PROTECTION")
    try:
        await run_in_threadpool(_account_repository_call, "delete_user", user_id, version=version)
    except UserNotFound:
        raise _auth_json_error(404, "USER_NOT_FOUND") from None
    except StaleUserVersion:
        raise _auth_json_error(409, "STALE_USER_VERSION") from None
    except AdminAccountProtected:
        raise _auth_json_error(409, "ADMIN_ACCOUNT_PROTECTED") from None
    except Exception as exc:
        logger.exception("Could not delete app-owned account")
        raise HTTPException(status_code=503, detail="Сервис аутентификации временно недоступен") from exc
    return Response(status_code=204)


@app.get("/api/config", dependencies=[Depends(require_authenticated)])
def config():
    return {
        "columns": ALL_COLUMNS,
        "default_export_columns": DEFAULT_EXPORT_COLUMNS,
        "row_types": ROW_TYPES,
        "statuses": STATUSES,
        "developer": DEVELOPER,
        "ocr_modes": {
            "standard": "Стандартный",
            "accurate": "Точный инженерный",
        },
        "ai": ai_service.public_config(),
        "sourcing": sourcing_service.public_config(),
        "settings": {
            "processing_mode": app_settings_service.settings.processing_mode,
            "processing_modes": list(PROCESSING_MODES),
            "available_processing_modes": coordinator.available_processing_modes(),
            "processing_status": coordinator.mode_status(),
            "warnings": app_settings_service.warnings_snapshot(),
        },
        "ai_first_experimental": {
            "enabled": AI_FIRST_UI_ENABLED,
            "fake_ocr_enabled": AI_FIRST_FAKE_OCR_ENABLED,
            "live_qwen_enabled": AI_FIRST_LIVE_ENABLED,
        },
    }


class LocalSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    base_url: str | None = None
    model: str | None = None


class YandexSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    folder_id: str | None = None
    vision_model: str | None = None
    llm_model: str | None = None
    vision_base_url: str | None = None
    llm_base_url: str | None = None
    chunk_pages: int | None = None
    request_timeout_s: float | None = None
    operation_timeout_s: float | None = None
    language_codes: list[str] | None = None


class PipelineSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool | None = None
    rules_enabled: bool | None = None
    validation_enabled: bool | None = None
    batch_size: int | None = None
    min_confidence: float | None = None


class LemanaB2BSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool | None = None
    environment: Literal["test", "prod"] | None = None
    client_id: str | None = None
    region_id: int | None = None
    request_timeout_s: float | None = None


class EtmIproSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool | None = None
    environment: Literal["test", "prod"] | None = None
    warehouse_codes: list[str] | str | None = None
    request_timeout_s: float | None = None
    base_url_override: str | None = None
    max_live_candidates: int | None = None


class VseinstrumentiSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool | None = None
    environment: Literal["test", "prod"] | None = None
    region_id: str | None = None
    request_timeout_s: float | None = None


class TstnSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: StrictBool | None = None
    request_timeout_s: float | None = None


class InternetSearchSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: StrictBool | None = None
    max_search_queries_per_job: StrictInt | None = Field(default=None, ge=2, le=4)
    daily_search_operation_limit: StrictInt | None = Field(default=None, ge=0, le=100)
    max_page_requests_per_job: StrictInt | None = Field(default=None, ge=1, le=20)
    max_published_cards: StrictInt | None = Field(default=None, ge=1, le=20)
    parallel_page_downloads: StrictInt | None = Field(default=None, ge=1, le=3)


class SourcingSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    provider: str | None = None
    demo_store_base_url: str | None = None
    lemana_b2b: LemanaB2BSettingsUpdate | None = None
    etm_ipro: EtmIproSettingsUpdate | None = None
    vseinstrumenti: VseinstrumentiSettingsUpdate | None = None
    tstn: TstnSettingsUpdate | None = None
    internet_search: InternetSearchSettingsUpdate | None = None


class OneCHistorySettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    structure_ai_enabled: StrictBool | None = None
    currency: StrictStr | None = None


class SettingsUpdate(BaseModel):
    """API keys are write-only and are stored in separate SecretStore entries."""

    model_config = ConfigDict(extra="ignore")

    processing_mode: Literal["local", "cloud", "hybrid"] | None = None
    local: LocalSettingsUpdate | None = None
    yandex: YandexSettingsUpdate | None = None
    pipeline: PipelineSettingsUpdate | None = None
    sourcing: SourcingSettingsUpdate | None = None
    one_c_history: OneCHistorySettingsUpdate | None = None
    api_key: str | None = None
    ai_api_key: str | None = None
    # Write-only: stored in SecretStore, never in settings.json or responses.
    lemana_client_secret: str | None = None
    etm_login: str | None = None
    etm_password: str | None = None
    # Write-only: the bearer credential is stored only in SecretStore.
    vseinstrumenti_bearer_token: str | None = None
    # TSTN secrets deliberately use Any here so FastAPI's request-validation
    # response cannot echo a malformed credential value. They are validated
    # manually with fixed, value-free messages in put_settings().
    tstn_service_identifier: Any = None
    tstn_client_key: Any = None
    tstn_x_sp_secret: Any = None
    # Dedicated Internet Search API key; write-only and never returned.
    internet_search_api_key: Any = None
    delete_yandex_api_key: bool = False
    delete_internet_search_api_key: StrictBool = False
    delete_yandex_ai_api_key: bool = False
    delete_lemana_client_secret: bool = False
    delete_etm_login: bool = False
    delete_etm_password: bool = False
    delete_vseinstrumenti_bearer_token: bool = False
    delete_tstn_authorization_credentials: StrictBool = False
    delete_tstn_x_sp_secret: StrictBool = False

    def __repr_args__(self):
        write_only = {
            "tstn_service_identifier",
            "tstn_client_key",
            "tstn_x_sp_secret",
            "internet_search_api_key",
        }
        for name, value in super().__repr_args__():
            yield name, "<write-only>" if name in write_only and value is not None else value


def _settings_public() -> dict:
    payload = app_settings_service.public()
    payload["sourcing"]["internet_search_readiness"] = _internet_search_readiness_payload()
    vision_key_configured = resolve_secret(
        os.environ.get("AVERON_YANDEX_VISION_API_KEY"),
        secret_store,
        YANDEX_API_KEY,
    ) is not None
    ai_key_configured = resolve_secret(
        os.environ.get("AVERON_YANDEX_AI_API_KEY"),
        secret_store,
        YANDEX_AI_API_KEY,
    ) is not None
    # Keep the legacy field as the Vision/OCR status.  It must not mean
    # "either credential is present".
    payload["yandex"]["api_key_configured"] = vision_key_configured
    payload["yandex"]["vision_api_key_configured"] = vision_key_configured
    payload["yandex"]["ai_api_key_configured"] = ai_key_configured
    payload["sourcing"]["lemana_b2b"]["client_secret_configured"] = resolve_secret(
        os.environ.get("AVERON_LEMANA_B2B_CLIENT_SECRET"),
        secret_store,
        LEMANA_B2B_CLIENT_SECRET,
    ) is not None
    payload["sourcing"]["etm_ipro"]["login_configured"] = resolve_secret(
        os.environ.get("AVERON_ETM_IPRO_LOGIN"), secret_store, ETM_IPRO_LOGIN
    ) is not None
    payload["sourcing"]["etm_ipro"]["password_configured"] = resolve_secret(
        os.environ.get("AVERON_ETM_IPRO_PASSWORD"), secret_store, ETM_IPRO_PASSWORD
    ) is not None
    try:
        vi_generation = app_settings_service.settings.sourcing.vseinstrumenti.credential_generation
        payload["sourcing"]["vseinstrumenti"]["bearer_token_configured"] = (
            secret_store.get(VSEINSTRUMENTI_BEARER_TOKEN_CONFIGURED) == vi_generation
        )
    except Exception:
        payload["sourcing"]["vseinstrumenti"]["bearer_token_configured"] = False
    try:
        tstn_generation = app_settings_service.settings.sourcing.tstn.credential_generation
        payload["sourcing"]["tstn"]["credentials_configured"] = (
            secret_store.get(TSTN_CREDENTIALS_CONFIGURED) == tstn_generation
        )
        payload["sourcing"]["tstn"]["x_sp_secret_configured"] = (
            secret_store.get(TSTN_X_SP_SECRET_CONFIGURED) == tstn_generation
        )
    except Exception:
        payload["sourcing"]["tstn"]["credentials_configured"] = False
        payload["sourcing"]["tstn"]["x_sp_secret_configured"] = False
    payload["secret_backend"] = secret_store.backend_name
    payload["secret_insecure"] = secret_store.is_insecure
    return payload


def _fail_closed_vseinstrumenti_credential_change() -> None:
    """Invalidate any generation that might have been partially written."""

    try:
        app_settings_service.update({
            "sourcing": {
                "vseinstrumenti": {"credential_generation": uuid4().hex},
            },
        })
    except Exception:
        # Even if persistence fails, try to remove the commit marker. Runtime
        # clients also compare their generation before resolving the token.
        pass
    try:
        secret_store.delete(VSEINSTRUMENTI_BEARER_TOKEN_CONFIGURED)
    except Exception:
        pass
    try:
        _rebuild_sourcing_runtime()
    except Exception:
        # Existing runtime instances are stale after generation invalidation.
        pass
    raise HTTPException(
        503,
        "Не удалось безопасно изменить учетные данные ВсеИнструменты.",
    ) from None


def _change_vseinstrumenti_credentials(patch: dict, token: str | None) -> None:
    """Change VI token and marker as one fail-closed generation transition."""

    # Reject invalid settings before temporarily disabling an existing token.
    app_settings_service.validate_update(patch)
    generation = patch["sourcing"]["vseinstrumenti"]["credential_generation"]
    with VI_CREDENTIAL_LOCK:
        try:
            # Disable every current runtime before changing either the token
            # or its generation-bound marker.
            secret_store.delete(VSEINSTRUMENTI_BEARER_TOKEN_CONFIGURED)
        except Exception:
            _fail_closed_vseinstrumenti_credential_change()
        try:
            app_settings_service.update(patch)
            if token is not None:
                secret_store.set(VSEINSTRUMENTI_BEARER_TOKEN, token)
                secret_store.set(VSEINSTRUMENTI_BEARER_TOKEN_CONFIGURED, generation)
            else:
                secret_store.delete(VSEINSTRUMENTI_BEARER_TOKEN)
            expected_marker = generation if token is not None else None
            if secret_store.get(VSEINSTRUMENTI_BEARER_TOKEN_CONFIGURED) != expected_marker:
                raise RuntimeError("VI credential marker verification failed")
        except Exception:
            _fail_closed_vseinstrumenti_credential_change()
        try:
            _rebuild_sourcing_runtime()
        except Exception:
            _fail_closed_vseinstrumenti_credential_change()


def _validate_tstn_admin_credential(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise HTTPException(400, f"Поле {field_name} должно быть непустой строкой.")
    normalized = value.strip()
    if (
        not normalized
        or len(normalized) > MAX_TSTN_CREDENTIAL_LENGTH
        or any(ord(char) < 32 or ord(char) == 127 for char in normalized)
    ):
        raise HTTPException(400, f"Поле {field_name} имеет недопустимый формат.")
    return normalized


def _tstn_credentials_from_request(request: SettingsUpdate) -> dict[str, Any]:
    raw_service = request.tstn_service_identifier
    raw_key = request.tstn_client_key
    raw_x_sp_secret = request.tstn_x_sp_secret
    pair_set = raw_service is not None or raw_key is not None
    if pair_set and (raw_service is None or raw_key is None):
        raise HTTPException(400, "Для ТЕХНОНИКОЛЬ необходимо передать пару service identifier и client key.")
    if pair_set and request.delete_tstn_authorization_credentials:
        raise HTTPException(400, "Нельзя одновременно установить и удалить credentials ТЕХНОНИКОЛЬ.")
    if raw_x_sp_secret is not None and request.delete_tstn_x_sp_secret:
        raise HTTPException(400, "Нельзя одновременно заменить и удалить X-SP-Secret.")
    return {
        "service_identifier": (
            _validate_tstn_admin_credential(raw_service, "tstn_service_identifier")
            if raw_service is not None else None
        ),
        "client_key": (
            _validate_tstn_admin_credential(raw_key, "tstn_client_key")
            if raw_key is not None else None
        ),
        "x_sp_secret": (
            _validate_tstn_admin_credential(raw_x_sp_secret, "tstn_x_sp_secret")
            if raw_x_sp_secret is not None else None
        ),
        "delete_authorization_credentials": request.delete_tstn_authorization_credentials,
        "delete_x_sp_secret": request.delete_tstn_x_sp_secret,
        "changed": bool(
            pair_set
            or request.delete_tstn_authorization_credentials
            or raw_x_sp_secret is not None
            or request.delete_tstn_x_sp_secret
        ),
    }


def _is_tstn_credential(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and len(value) <= MAX_TSTN_CREDENTIAL_LENGTH
        and value == value.strip()
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
    )


def _fail_closed_tstn_credential_change() -> None:
    """Invalidate generation-bound markers after any partial credential write."""

    for marker in (TSTN_CREDENTIALS_CONFIGURED, TSTN_X_SP_SECRET_CONFIGURED):
        try:
            secret_store.delete(marker)
        except Exception:
            pass
    try:
        app_settings_service.update({
            "sourcing": {"tstn": {"credential_generation": uuid4().hex}},
        })
    except Exception:
        pass
    try:
        _rebuild_sourcing_runtime()
    except Exception:
        pass
    raise HTTPException(
        503,
        "Не удалось безопасно изменить учётные данные ТЕХНОНИКОЛЬ.",
    ) from None


def _change_tstn_credentials(
    patch: dict,
    *,
    service_identifier: str | None,
    client_key: str | None,
    x_sp_secret: str | None,
    delete_authorization_credentials: bool,
    delete_x_sp_secret: bool,
) -> None:
    """Rotate the generation and commit SecretStore values behind markers."""

    generation = uuid4().hex
    patch.setdefault("sourcing", {}).setdefault("tstn", {})[
        "credential_generation"
    ] = generation
    app_settings_service.validate_update(patch)

    pair_is_being_set = service_identifier is not None and client_key is not None
    pair_is_being_deleted = delete_authorization_credentials
    x_sp_is_being_set = x_sp_secret is not None
    x_sp_is_being_deleted = delete_x_sp_secret

    with TSTN_CREDENTIAL_LOCK:
        old_generation = app_settings_service.settings.sourcing.tstn.credential_generation
        preserve_pair = False
        preserve_x_sp_secret = False
        old_service = old_key = old_x_sp_secret = None
        try:
            old_pair_marker = secret_store.get(TSTN_CREDENTIALS_CONFIGURED)
            old_x_sp_marker = secret_store.get(TSTN_X_SP_SECRET_CONFIGURED)
            if (
                not pair_is_being_set
                and not pair_is_being_deleted
                and old_pair_marker == old_generation
            ):
                old_service = secret_store.get(TSTN_SERVICE_IDENTIFIER)
                old_key = secret_store.get(TSTN_CLIENT_KEY)
                preserve_pair = _is_tstn_credential(old_service) and _is_tstn_credential(old_key)
            if (
                not x_sp_is_being_set
                and not x_sp_is_being_deleted
                and old_x_sp_marker == old_generation
            ):
                old_x_sp_secret = secret_store.get(TSTN_X_SP_SECRET)
                preserve_x_sp_secret = _is_tstn_credential(old_x_sp_secret)
        except Exception:
            raise HTTPException(
                503,
                "Не удалось безопасно проверить конфигурацию ТЕХНОНИКОЛЬ.",
            ) from None

        try:
            # Mark the old generation unavailable before settings or values move.
            secret_store.delete(TSTN_CREDENTIALS_CONFIGURED)
            secret_store.delete(TSTN_X_SP_SECRET_CONFIGURED)
            app_settings_service.update(patch)

            if pair_is_being_set:
                secret_store.set(TSTN_SERVICE_IDENTIFIER, service_identifier)
                secret_store.set(TSTN_CLIENT_KEY, client_key)
            elif pair_is_being_deleted:
                secret_store.delete(TSTN_SERVICE_IDENTIFIER)
                secret_store.delete(TSTN_CLIENT_KEY)

            if x_sp_is_being_set:
                secret_store.set(TSTN_X_SP_SECRET, x_sp_secret)
            elif x_sp_is_being_deleted:
                secret_store.delete(TSTN_X_SP_SECRET)

            if pair_is_being_set:
                if (
                    secret_store.get(TSTN_SERVICE_IDENTIFIER) != service_identifier
                    or secret_store.get(TSTN_CLIENT_KEY) != client_key
                ):
                    raise RuntimeError("TSTN credential write verification failed")
                preserve_pair = True
            elif pair_is_being_deleted:
                if (
                    secret_store.get(TSTN_SERVICE_IDENTIFIER) is not None
                    or secret_store.get(TSTN_CLIENT_KEY) is not None
                ):
                    raise RuntimeError("TSTN credential deletion verification failed")
                preserve_pair = False
            elif preserve_pair:
                if (
                    secret_store.get(TSTN_SERVICE_IDENTIFIER) != old_service
                    or secret_store.get(TSTN_CLIENT_KEY) != old_key
                ):
                    raise RuntimeError("TSTN credential consistency check failed")

            if x_sp_is_being_set:
                if secret_store.get(TSTN_X_SP_SECRET) != x_sp_secret:
                    raise RuntimeError("TSTN X-SP-Secret write verification failed")
                preserve_x_sp_secret = True
            elif x_sp_is_being_deleted:
                if secret_store.get(TSTN_X_SP_SECRET) is not None:
                    raise RuntimeError("TSTN X-SP-Secret deletion verification failed")
                preserve_x_sp_secret = False
            elif preserve_x_sp_secret:
                if secret_store.get(TSTN_X_SP_SECRET) != old_x_sp_secret:
                    raise RuntimeError("TSTN X-SP-Secret consistency check failed")

            if preserve_pair:
                secret_store.set(TSTN_CREDENTIALS_CONFIGURED, generation)
            if preserve_x_sp_secret:
                secret_store.set(TSTN_X_SP_SECRET_CONFIGURED, generation)
            if (
                secret_store.get(TSTN_CREDENTIALS_CONFIGURED)
                != (generation if preserve_pair else None)
                or secret_store.get(TSTN_X_SP_SECRET_CONFIGURED)
                != (generation if preserve_x_sp_secret else None)
            ):
                raise RuntimeError("TSTN configuration marker verification failed")
            _rebuild_sourcing_runtime()
        except Exception:
            _fail_closed_tstn_credential_change()


@app.get("/api/settings", dependencies=[Depends(require_admin)])
def get_settings():
    return _settings_public()


@app.put("/api/settings", dependencies=[Depends(require_admin)])
def put_settings(request: SettingsUpdate):
    global demo_store_provider, sourcing_provider, sourcing_repository, sourcing_runtime, sourcing_service

    tstn_credentials = _tstn_credentials_from_request(request)
    raw_internet_search_key = request.internet_search_api_key
    if raw_internet_search_key is not None and not isinstance(raw_internet_search_key, str):
        raise HTTPException(400, "Ключ Yandex Search API имеет недопустимый формат.")
    internet_search_key = (
        raw_internet_search_key.strip()
        if isinstance(raw_internet_search_key, str) else ""
    )
    if internet_search_key and (
        len(internet_search_key) > 4096
        or any(ord(char) < 32 or ord(char) == 127 for char in internet_search_key)
    ):
        raise HTTPException(400, "Ключ Yandex Search API имеет недопустимый формат.")
    if internet_search_key and request.delete_internet_search_api_key:
        raise HTTPException(400, "Нельзя одновременно сохранить и удалить ключ Yandex Search API.")
    if internet_search_key and getattr(secret_store, "is_insecure", None) is not False:
        raise HTTPException(
            409,
            "Ключ Yandex Search API нельзя сохранить: защищённое хранилище недоступно. "
            "На Linux ключ задаётся отдельным systemd credential.",
        )
    vi_token = (request.vseinstrumenti_bearer_token or "").strip()
    if vi_token and request.delete_vseinstrumenti_bearer_token:
        raise HTTPException(400, "Нельзя одновременно сохранить и удалить токен ВсеИнструменты.")
    if vi_token and not is_valid_bearer_token(vi_token):
        raise HTTPException(400, "Токен ВсеИнструменты имеет недопустимый формат.")
    rotate_vi_generation = bool(vi_token) or request.delete_vseinstrumenti_bearer_token
    if tstn_credentials["changed"] and rotate_vi_generation:
        raise HTTPException(400, "Учётные данные поставщиков изменяются отдельными операциями.")
    other_credential_changes = any((
        request.api_key is not None and bool(request.api_key.strip()),
        request.ai_api_key is not None and bool(request.ai_api_key.strip()),
        request.lemana_client_secret is not None and bool(request.lemana_client_secret.strip()),
        request.etm_login is not None and bool(request.etm_login.strip()),
        request.etm_password is not None and bool(request.etm_password.strip()),
        request.delete_yandex_api_key,
        bool(internet_search_key),
        request.delete_internet_search_api_key,
        request.delete_yandex_ai_api_key,
        request.delete_lemana_client_secret,
        request.delete_etm_login,
        request.delete_etm_password,
    ))
    if tstn_credentials["changed"] and other_credential_changes:
        raise HTTPException(400, "Учётные данные поставщиков изменяются отдельными операциями.")

    if request.api_key is not None and request.api_key.strip():
        secret_store.set(YANDEX_API_KEY, request.api_key.strip())
    if internet_search_key:
        secret_store.set(YANDEX_SEARCH_API_KEY, internet_search_key)
    if request.ai_api_key is not None and request.ai_api_key.strip():
        secret_store.set(YANDEX_AI_API_KEY, request.ai_api_key.strip())
    if request.lemana_client_secret is not None and request.lemana_client_secret.strip():
        secret_store.set(LEMANA_B2B_CLIENT_SECRET, request.lemana_client_secret.strip())
    if request.etm_login is not None and request.etm_login.strip():
        secret_store.set(ETM_IPRO_LOGIN, request.etm_login.strip())
    if request.etm_password is not None and request.etm_password.strip():
        secret_store.set(ETM_IPRO_PASSWORD, request.etm_password.strip())
    if request.delete_yandex_api_key:
        secret_store.delete(YANDEX_API_KEY)
    if request.delete_internet_search_api_key:
        secret_store.delete(YANDEX_SEARCH_API_KEY)
    if request.delete_yandex_ai_api_key:
        secret_store.delete(YANDEX_AI_API_KEY)
    if request.delete_lemana_client_secret:
        secret_store.delete(LEMANA_B2B_CLIENT_SECRET)
    if request.delete_etm_login:
        secret_store.delete(ETM_IPRO_LOGIN)
    if request.delete_etm_password:
        secret_store.delete(ETM_IPRO_PASSWORD)
    patch = request.model_dump(
        exclude_none=True,
        exclude={
            "api_key",
            "ai_api_key",
            "lemana_client_secret",
            "delete_yandex_api_key",
            "internet_search_api_key",
            "delete_internet_search_api_key",
            "delete_yandex_ai_api_key",
            "delete_lemana_client_secret",
            "etm_login",
            "etm_password",
            "delete_etm_login",
            "delete_etm_password",
            "vseinstrumenti_bearer_token",
            "delete_vseinstrumenti_bearer_token",
            "tstn_service_identifier",
            "tstn_client_key",
            "tstn_x_sp_secret",
            "delete_tstn_authorization_credentials",
            "delete_tstn_x_sp_secret",
        },
    )
    patch = {key: value for key, value in patch.items() if value is not None}
    if rotate_vi_generation:
        patch.setdefault("sourcing", {}).setdefault("vseinstrumenti", {})[
            "credential_generation"
        ] = uuid4().hex
    try:
        if rotate_vi_generation:
            _change_vseinstrumenti_credentials(patch, vi_token or None)
        elif tstn_credentials["changed"]:
            _change_tstn_credentials(
                patch,
                service_identifier=tstn_credentials["service_identifier"],
                client_key=tstn_credentials["client_key"],
                x_sp_secret=tstn_credentials["x_sp_secret"],
                delete_authorization_credentials=tstn_credentials["delete_authorization_credentials"],
                delete_x_sp_secret=tstn_credentials["delete_x_sp_secret"],
            )
        else:
            app_settings_service.update(patch)
            _rebuild_sourcing_runtime()
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        location = ".".join(str(part) for part in first.get("loc", ()))
        raise HTTPException(400, f"Недопустимые настройки {location}: {first.get('msg', '')}") from exc
    return _settings_public()


@app.delete("/api/settings/yandex-api-key", dependencies=[Depends(require_admin)])
def delete_yandex_api_key():
    secret_store.delete(YANDEX_API_KEY)
    return {"deleted": True}


@app.delete("/api/settings/internet-search-api-key", dependencies=[Depends(require_admin)])
def delete_internet_search_api_key():
    secret_store.delete(YANDEX_SEARCH_API_KEY)
    _rebuild_sourcing_runtime()
    return {"deleted": True}


@app.delete("/api/settings/yandex-ai-api-key", dependencies=[Depends(require_admin)])
def delete_yandex_ai_api_key():
    secret_store.delete(YANDEX_AI_API_KEY)
    return {"deleted": True}


@app.delete("/api/settings/lemana-client-secret", dependencies=[Depends(require_admin)])
def delete_lemana_client_secret():
    secret_store.delete(LEMANA_B2B_CLIENT_SECRET)
    _rebuild_sourcing_runtime()
    return {"deleted": True}


@app.delete("/api/settings/etm-ipro-login", dependencies=[Depends(require_admin)])
def delete_etm_ipro_login():
    secret_store.delete(ETM_IPRO_LOGIN)
    _rebuild_sourcing_runtime()
    return {"deleted": True}


@app.delete("/api/settings/etm-ipro-password", dependencies=[Depends(require_admin)])
def delete_etm_ipro_password():
    secret_store.delete(ETM_IPRO_PASSWORD)
    _rebuild_sourcing_runtime()
    return {"deleted": True}


@app.delete("/api/settings/vseinstrumenti-bearer-token", dependencies=[Depends(require_admin)])
def delete_vseinstrumenti_bearer_token():
    _change_vseinstrumenti_credentials({
        "sourcing": {
            "vseinstrumenti": {"credential_generation": uuid4().hex},
        },
    }, None)
    return {"deleted": True}


@app.delete("/api/settings/tstn-authorization-credentials", dependencies=[Depends(require_admin)])
def delete_tstn_authorization_credentials():
    _change_tstn_credentials(
        {},
        service_identifier=None,
        client_key=None,
        x_sp_secret=None,
        delete_authorization_credentials=True,
        delete_x_sp_secret=False,
    )
    return {"deleted": True}


@app.delete("/api/settings/tstn-x-sp-secret", dependencies=[Depends(require_admin)])
def delete_tstn_x_sp_secret():
    _change_tstn_credentials(
        {},
        service_identifier=None,
        client_key=None,
        x_sp_secret=None,
        delete_authorization_credentials=False,
        delete_x_sp_secret=True,
    )
    return {"deleted": True}


@app.post("/api/documents", dependencies=[Depends(require_authenticated)])
async def upload_document(file: UploadFile = File(...), user: CurrentUser = Depends(require_authenticated)):
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Поддерживаются только PDF-файлы")
    max_bytes = 250 * 1024 * 1024
    total = 0
    source_digest = hashlib.sha256()
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as temporary:
        temp_path = Path(temporary.name)
        try:
            while chunk := await file.read(1024 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(413, "Размер PDF превышает 250 МБ")
                source_digest.update(chunk)
                temporary.write(chunk)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise

    try:
        inspection = pdf_service.inspect(temp_path)
        workspace = workspace_service.create(
            temp_path,
            {
                "filename": filename,
                "page_count": inspection["page_count"],
                "title": (
                    Path(filename).stem
                    if inspection["title"] == temp_path.stem
                    else inspection["title"]
                ),
                "size": total,
                **({"uploaded_by_user_id": _job_owner_id(user)} if auth_config().mode == "session" else {}),
            },
            source_sha256=source_digest.hexdigest(),
        )
        from averon_import.services.ai_first.private_acl import secure_private_path
        secure_private_path(workspace.pdf_path, directory=False)
        metadata = workspace_service.read_json(workspace.metadata_path)
        return _public_document_metadata(metadata)
    except Exception as exc:
        raise HTTPException(400, f"Не удалось открыть PDF: {exc}") from exc
    finally:
        temp_path.unlink(missing_ok=True)


@app.get("/api/documents", dependencies=[Depends(require_authenticated)])
def list_documents(limit: int = 50, user: CurrentUser = Depends(require_authenticated)):
    documents = []
    for item in workspace_service.list_recent(limit):
        try:
            _assert_ai_first_document_access(item["document_id"], user)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            continue
        documents.append(item)
    return {"documents": documents}


@app.delete("/api/admin/documents/{document_id}", dependencies=[Depends(require_admin)])
def delete_document_workspace(document_id: str):
    try:
        document_id = validate_document_id(document_id)
    except ValueError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    if not document_activity_registry.begin_delete(document_id):
        raise HTTPException(
            409,
            "Документ сейчас используется. Повторите удаление после завершения операции.",
        )

    tombstone: Path | None = None
    try:
        with document_mutation_locks.for_document(document_id):
            # Re-check under the canonical mutation lock after blocking new
            # lifecycle leases. The directory rename is atomic on this volume.
            workspace_service.get(document_id)
            tombstone = workspace_service.move_to_tombstone(document_id)
    except FileNotFoundError as exc:
        document_activity_registry.cancel_delete(document_id)
        raise HTTPException(404, "Документ не найден") from exc
    except OSError as exc:
        document_activity_registry.cancel_delete(document_id)
        logger.exception("Unable to move document workspace to deletion tombstone")
        raise HTTPException(500, "Не удалось безопасно удалить документ.") from exc

    freed_bytes: int | None = None
    cleanup_root = web_filesystem_path(tombstone) if web_filesystem_path(tombstone / "web").is_dir() else tombstone
    try:
        try:
            freed_bytes = workspace_service.tree_size_bytes(cleanup_root)
        except OSError:
            logger.exception("Unable to determine deleted workspace size: %s", tombstone)
        shutil.rmtree(cleanup_root)
    except OSError as exc:
        document_activity_registry.finish_delete(document_id)
        logger.exception("Workspace tombstone requires administrator cleanup: %s", tombstone)
        content = {
            "detail": "Документ удалён из списка, но не удалось полностью очистить его файлы.",
            "error": {"code": "DOCUMENT_REMOVED_CLEANUP_PENDING", "deleted": True},
        }
        if freed_bytes is not None:
            content["freed_bytes"] = freed_bytes
        return JSONResponse(status_code=500, content=content)
    document_activity_registry.finish_delete(document_id)
    return {"deleted": True, "document_id": document_id, "freed_bytes": freed_bytes}


@app.get(
    "/api/documents/{document_id}",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity)],
)
def get_document(document_id: str):
    try:
        workspace = workspace_service.get(document_id)
        metadata = workspace_service.read_json(workspace.metadata_path)
        if not isinstance(metadata, dict):
            raise HTTPException(404, "Метаданные документа недоступны")
        return {
            **_public_document_metadata(metadata),
            "has_result": workspace.result_path.is_file(),
            "has_review_decisions": workspace.review_decisions_path.is_file(),
            "has_ai_first_result": (workspace.root / "ai_first" / "transcription.json").is_file(),
        }
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    except (OSError, ValueError, TypeError) as exc:
        raise HTTPException(409, "Метаданные документа повреждены") from exc


@app.get(
    "/api/documents/{document_id}/page/{page_number}",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity)],
)
def page_image(document_id: str, page_number: int, dpi: int = 110):
    try:
        workspace = workspace_service.get(document_id)
        metadata = workspace_service.read_json(workspace.metadata_path)
        if page_number < 1 or page_number > metadata["page_count"]:
            raise HTTPException(404, "Страница не найдена")
        dpi = max(72, min(dpi, 300))
        cache = workspace.pages_dir / f"page-{page_number}-{dpi}.png"
        if not cache.exists():
            pdf_service.render_page_to_path(
                workspace.pdf_path, page_number, cache, dpi=dpi
            )
        return document_file_response(document_id, cache, media_type="image/png")
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc


@app.post(
    "/api/documents/{document_id}/suggest-pages",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity)],
)
def suggest_pages(
    document_id: str,
    user: CurrentUser = Depends(require_authenticated),
):
    try:
        workspace = workspace_service.get(document_id)
        metadata = workspace_service.read_json(workspace.metadata_path)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc

    def run(progress):
        return recognition_service.suggest_pages(
            workspace.pdf_path, workspace.pages_dir, metadata["page_count"], progress
        )

    return _submit_document_job(
        document_id,
        run,
        kind="suggest_pages",
        owner_id=_job_owner_id(user),
        dedupe_key=stable_fingerprint({"kind": "suggest_pages", "document_id": document_id}),
    ).public()


@app.post(
    "/api/documents/{document_id}/recognize",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity)],
)
def recognize(
    document_id: str,
    request: RecognitionRequest,
    user: CurrentUser = Depends(require_authenticated),
):
    try:
        workspace = workspace_service.get(document_id)
        metadata = workspace_service.read_json(workspace.metadata_path)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc

    pages = sorted(set(request.pages))
    if not pages:
        raise HTTPException(400, "Не выбраны страницы")
    invalid = [page for page in pages if page < 1 or page > metadata["page_count"]]
    if invalid:
        raise HTTPException(400, f"Некорректные страницы: {invalid}")
    crop = request.crop.model_dump() if request.crop else None

    if request.ai_provider != "off":
        try:
            ai_service.ensure_provider(request.ai_provider)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    try:
        coordinator.resolve(request.processing_mode, ai_provider=request.ai_provider)
    except ProcessingError as exc:
        raise HTTPException(400, str(exc)) from exc

    options = ProcessOptions(
        pages_dir=workspace.pages_dir,
        pages=pages,
        crop=crop,
        dpi=request.dpi,
        ocr_mode=request.ocr_mode,
        ai_provider=request.ai_provider,
    )

    with document_mutation_locks.for_document(document_id):
        before_recognition = workspace_service.read_json(workspace.result_path, default={})
        recognition_base_revision = _result_revision(before_recognition)

    def run(progress):
        result = coordinator.process_document(
            workspace.pdf_path, request.processing_mode, options, progress
        )
        with document_mutation_locks.for_document(document_id):
            current = workspace_service.read_json(workspace.result_path, default={})
            if _result_revision(current) != recognition_base_revision:
                raise RuntimeError(
                    "Документ изменён во время распознавания. Новый результат не применён."
                )
            store = ReviewDecisionStore(workspace.review_decisions_path)
            decisions, ledger_revision = store.load_snapshot()
            document_fingerprint = _source_fingerprint(workspace)
            result = human_review_service.apply_saved_decisions(
                result, decisions, document_fingerprint
            )
            result["review_ledger_revision"] = ledger_revision
            result["review_projection_version"] = REVIEW_PROJECTION_VERSION
            result["revision"] = recognition_base_revision + 1
            workspace_service.write_json(workspace.result_path, result)
        return result

    job = _submit_document_job(
        document_id,
        run,
        kind="recognition",
        owner_id=_job_owner_id(user),
        dedupe_key=stable_fingerprint({
            "kind": "recognition",
            "document_id": document_id,
            "base_revision": recognition_base_revision,
            "pages": pages,
            "crop": crop,
            "dpi": request.dpi,
            "processing_mode": request.processing_mode,
            "ocr_mode": request.ocr_mode,
            "ai_provider": request.ai_provider,
        }),
    )
    return job.public()


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str, user: CurrentUser = Depends(require_authenticated)):
    runtime = _active_durable_runtime()
    if runtime is not None and job_id.startswith("dj_"):
        from averon_import.services.ai_first.coordination_contracts import CoordinationError
        try:
            return runtime.public_job(job_id, owner_id=_job_owner_id(user))
        except CoordinationError as exc:
            if exc.code in {"durable_job_not_found", "document_authorization_mismatch"}:
                raise HTTPException(404, detail={"code": "JOB_NOT_FOUND", "message": "Задание не найдено"}) from None
            raise HTTPException(409, detail={"code": exc.code}) from None
    try:
        return job_service.get_public(job_id, owner_id=_job_owner_id(user))
    except KeyError as exc:
        raise HTTPException(
            404,
            detail={"code": "JOB_NOT_FOUND", "message": "Задание не найдено"},
        ) from exc


class AIFirstCropRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    page_number: StrictInt = Field(ge=1)
    x: float = Field(ge=0, lt=1, allow_inf_nan=False)
    y: float = Field(ge=0, lt=1, allow_inf_nan=False)
    width: float = Field(gt=0, le=1, allow_inf_nan=False)
    height: float = Field(gt=0, le=1, allow_inf_nan=False)

    @model_validator(mode="after")
    def within_page(self):
        if self.x + self.width > 1 or self.y + self.height > 1:
            raise ValueError("crop_outside_page")
        return self


class AIFirstRecognizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    mode: Literal["fake", "qwen"]
    pages: list[StrictInt] | None = None
    retry_pages: list[StrictInt] = Field(default_factory=list)
    user_context: StrictStr | None = None
    live_acknowledged: StrictBool = False
    start_new_run: StrictBool = False
    crop: AIFirstCropRequest | None = None

    @field_validator("user_context")
    @classmethod
    def validate_context(cls, value):
        from averon_import.services.ocr.qwen_vision_client import validate_user_context

        try:
            return validate_user_context(value)
        except Exception as exc:
            raise ValueError(getattr(exc, "code", "invalid_user_context")) from None


class AIFirstReviewMutationRequest(BaseModel):
    review_token: StrictStr | None = Field(default=None, min_length=64, max_length=64)


class AIFirstSaveDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    review_token: StrictStr = Field(min_length=64, max_length=64)
    edits: EditorEdits


class AIFirstRowDecisionRequest(AIFirstReviewMutationRequest):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    record_id: StrictStr
    disposition: Literal["confirmed", "corrected", "excluded"]
    values: dict[StrictStr, StrictStr] = Field(default_factory=dict)
    confirmed: StrictBool = True

    @model_validator(mode="after")
    def bounded_values(self):
        if len(self.values) > 64 or any(len(key) > 64 or len(value) > 2000 for key, value in self.values.items()):
            raise ValueError("review_values_out_of_range")
        if sum(len(key) + len(value) for key, value in self.values.items()) > 30_000:
            raise ValueError("review_values_out_of_range")
        return self


class AIFirstRowRoleRequest(AIFirstReviewMutationRequest):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    record_id: StrictStr
    role: AIHumanRowRole
    parent_record_id: StrictStr | None = None


class AIFirstBulkConfirmRequest(AIFirstReviewMutationRequest):
    model_config = ConfigDict(extra="forbid")

    record_ids: list[StrictStr] = Field(min_length=1, max_length=500)


class AIFirstBulkRoleRequest(AIFirstReviewMutationRequest):
    model_config = ConfigDict(extra="forbid")

    record_ids: list[StrictStr] = Field(min_length=1, max_length=500)
    role: Literal["standalone_item", "header", "column_numbering", "section", "continuation", "note"]


def require_ai_first_enabled():
    if not AI_FIRST_UI_ENABLED:
        raise HTTPException(404, "Экспериментальный режим выключен")


class AIFirstAddRowRequest(AIFirstReviewMutationRequest):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    page_number: StrictInt = Field(ge=1)
    values: dict[StrictStr, StrictStr]

    @model_validator(mode="after")
    def bounded_values(self):
        if not self.values or len(self.values) > 64 or any(len(key) > 64 or len(value) > 2000 for key, value in self.values.items()):
            raise ValueError("review_values_out_of_range")
        if sum(len(key) + len(value) for key, value in self.values.items()) > 30_000:
            raise ValueError("review_values_out_of_range")
        return self


class AIFirstPageRequest(AIFirstReviewMutationRequest):
    model_config = ConfigDict(extra="forbid")

    page_number: StrictInt = Field(ge=1)


class AIFirstPilotExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    page_numbers: list[StrictInt] = Field(min_length=1, max_length=MAX_PILOT_EXPORT_PAGES)

    @model_validator(mode="after")
    def unique_pages(self):
        if len(set(self.page_numbers)) != len(self.page_numbers):
            raise ValueError("duplicate_page_scope")
        return self


class AIFirstResolveIssueRequest(AIFirstReviewMutationRequest):
    model_config = ConfigDict(extra="forbid")

    issue_id: StrictStr
    detail: StrictStr = Field(min_length=1, max_length=2000)


def _ai_first_store(workspace):
    return AIWorkspaceStore(workspace.root)


def _ai_first_read_state(workspace):
    store = _ai_first_store(workspace)
    raw_draft = store.read("transcription.json")
    raw_review = store.read("review.json")
    raw_report = store.read("report.json")
    if raw_draft is None or raw_review is None or raw_report is None:
        raise HTTPException(404, detail={"code": "AI_FIRST_RESULT_NOT_FOUND", "message": "Результат AI-first ещё не сохранён."})
    try:
        draft = AIDocumentDraft.model_validate(raw_draft)
        review = AIReviewState.model_validate_json(json.dumps(raw_review, ensure_ascii=False))
        current_editor(draft, store.read("editor-draft.json"))
    except (ValidationError, DraftEditError):
        raise HTTPException(409, detail={"code": "AI_FIRST_STATE_INVALID", "message": "Сохранённое состояние проверки повреждено."}) from None
    return store, draft, review, raw_report


def _ai_first_page_counts(draft: AIDocumentDraft) -> dict[str, int]:
    rows = [row for page in draft.pages for table in page.tables for row in table.rows]
    cells = [cell for row in rows for cell in row.raw_cells]
    return {"tables": sum(len(page.tables) for page in draft.pages), "rows": len(rows), "cells": len(cells)}


def _build_ai_first_runtime(request, page_count):
    if request.mode == "fake":
        adapter = SyntheticPageAdapter(request.user_context)
        fake_request_limit = min(10000, max(1, page_count * 2))
        config = OrchestrationConfig(
            concurrency=1,
            dpi=150,
            max_requests=fake_request_limit,
            requests_per_minute=fake_request_limit,
            tokens_per_minute=fake_request_limit,
            max_budget_rub=Decimal(fake_request_limit) / Decimal("1000"),
            pricing=TokenPricing(
                profile_id="synthetic-no-billing",
                input_rub_per_1k=Decimal("1"),
                output_rub_per_1k=Decimal("1"),
            ),
            max_pages=max(1, page_count),
        )
    else:
        adapter, config = build_live_qwen_runtime(
            settings=app_settings_service.settings.yandex,
            secret_store=secret_store,
            quota_registry=ai_first_quota_registry,
            user_context=request.user_context,
            page_count=page_count,
        )
    return adapter, config


@app.post(
    "/api/documents/{document_id}/ai-first/recognize",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
async def recognize_ai_first(
    document_id: str,
    http_request: Request,
    user: CurrentUser = Depends(require_authenticated),
):
    try:
        request = AIFirstRecognizeRequest.model_validate(await http_request.json())
    except (ValidationError, ValueError, TypeError):
        raise HTTPException(
            422,
            detail={"code": "AI_FIRST_INVALID_REQUEST", "message": "Проверьте режим, выбор страниц и длину подсказки."},
        ) from None
    if request.mode == "fake" and not AI_FIRST_FAKE_OCR_ENABLED:
        raise HTTPException(403, "Синтетический режим не разрешён конфигурацией сервера")
    if request.mode == "qwen" and not AI_FIRST_LIVE_ENABLED:
        raise HTTPException(403, "Qwen Vision не включён конфигурацией локального сервера")
    if request.mode == "qwen" and not request.live_acknowledged:
        raise HTTPException(400, "Перед отправкой подтвердите возможную тарификацию запросов.")
    if request.mode == "fake" and _durable_path_active():
        # This opt-in composition has one durable source for page progress and
        # review publication. Do not let the legacy synthetic job overwrite it.
        raise HTTPException(409, detail={"code": "durable_runtime_requires_qwen"})
    try:
        workspace = workspace_service.get(document_id)
        metadata = workspace_service.read_json(workspace.metadata_path)
        page_count = int(metadata["page_count"])
    except (FileNotFoundError, KeyError, TypeError, ValueError):
        raise HTTPException(404, "Документ не найден") from None
    if (auth_config().mode == "session" and metadata.get("uploaded_by_user_id")
            and metadata["uploaded_by_user_id"] != _job_owner_id(user) and user.role is not Role.ADMIN):
        raise HTTPException(404, "Документ не найден")
    pages = sorted(set(request.pages if request.pages is not None else range(1, page_count + 1)))
    if not pages or any(type(page) is not int or page < 1 or page > page_count for page in pages):
        raise HTTPException(400, "Некорректный выбор страниц")
    retry_pages = set(request.retry_pages)
    if request.start_new_run and retry_pages:
        raise HTTPException(400, "Новый запуск не может продолжать страницы старого checkpoint.")
    if len(retry_pages) != len(request.retry_pages) or not retry_pages.issubset(pages):
        raise HTTPException(400, "Страницы для продолжения должны входить в выбранный диапазон.")

    store = _ai_first_store(workspace)
    try:
        store.ensure()
        if auth_config().mode == "session" or _durable_path_active():
            with document_mutation_locks.for_document(document_id):
                access = store.read("access.json")
                if access is None:
                    old_review = store.read("review.json") or {}
                    legacy_reviewers = sorted({event["reviewer_id"] for event in old_review.get("history", []) if event.get("reviewer_id")})
                    owner_id = metadata.get("uploaded_by_user_id") or (
                        legacy_reviewers[0] if legacy_reviewers else _job_owner_id(user))
                    if (_durable_path_active() and not _durable_owner_is_admin(
                            os.environ.get("AVERON_AI_DURABLE_TENANT_ID", ""), _job_owner_id(user))
                            and _job_owner_id(user) not in (owner_id, *legacy_reviewers)):
                        raise HTTPException(404, "Документ не найден")
                    store.write("access.json", {"version": 1, "owner_id": owner_id,
                                                "legacy_reviewer_ids": legacy_reviewers})
                else:
                    _assert_ai_first_document_access(document_id, user)
    except RuntimeError:
        raise HTTPException(503, "Не удалось подтвердить защищённое локальное хранилище.") from None

    if request.crop is not None and request.crop.page_number not in pages:
        raise HTTPException(400, "Область должна относиться к выбранной странице.")
    if request.mode == "qwen" and _durable_path_active():
        runtime = _active_durable_runtime()
        if runtime is None:
            raise HTTPException(503, "Durable AI-first runtime недоступен")
        try:
            return await runtime.submit(
                workspace, owner_id=_job_owner_id(user), pages=tuple(pages),
                retry_pages=tuple(sorted(retry_pages)), user_context=request.user_context or "",
                crop=((request.crop.page_number, request.crop.x, request.crop.y,
                       request.crop.width, request.crop.height) if request.crop is not None else None),
                start_new_run=request.start_new_run,
            )
        except Exception as exc:
            code = getattr(exc, "code", None)
            if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
                code = "durable_submission_failed"
            if code == "document_authorization_mismatch":
                raise HTTPException(404, "Документ не найден") from None
            if code == "durable_runtime_unavailable":
                raise HTTPException(503, detail={"code": code}) from None
            raise HTTPException(409, detail={"code": code,
                "message": "Durable запуск не принят; финансовая отправка не выполнена."}) from None
    try:
        prepared_adapter, prepared_config = _build_ai_first_runtime(request, page_count)
        if request.crop is not None:
            crop = request.crop
            prepared_config = prepared_config.model_copy(update={"page_regions": {
                crop.page_number: (crop.x, crop.y, crop.width, crop.height),
            }})
        if len(pages) > prepared_config.max_requests:
            raise OrchestrationError("local_request_limit_exceeded")
        prepared_run_id, prepared_checkpoint_path = store.select_run(document_id)
        identity = await inspect_pdf_async(
            workspace.pdf_path, prepared_adapter, prepared_config, run_id=prepared_run_id,
        )
        manifest = prepared_checkpoint_path / "manifest.json"
        if not request.start_new_run and manifest.exists():
            from averon_import.services.ai_first.private_acl import verify_private_tree
            verify_private_tree(prepared_checkpoint_path)
            expected = {"format_version": 2, "identity": identity.model_dump(mode="json"),
                        "identity_fingerprint": identity.fingerprint}
            if json.loads(manifest.read_text(encoding="utf-8")) != expected:
                raise OrchestrationError("checkpoint_identity_mismatch")
    except Exception as exc:
        code = getattr(exc, "code", None) or (str(exc) if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", str(exc)) else "ai_first_preflight_failed")
        mismatch = code == "checkpoint_identity_mismatch"
        raise HTTPException(409, detail={"code": code, "can_start_new_run": mismatch,
            "message": "Настройки отличаются от сохранённого запуска. Создайте новый запуск; прежние результаты и правки будут сохранены." if mismatch else "Локальная проверка не пройдена. Проверьте настройки и выбранную область; запрос не отправлен."}) from None

    cancellation = AICancellationSignal()

    def run(progress):
        try:
            adapter, config = prepared_adapter, prepared_config
            if request.start_new_run:
                with document_mutation_locks.for_document(document_id):
                    run_id, checkpoint_path = store.select_run(document_id, new_run=True)
            else:
                run_id, checkpoint_path = prepared_run_id, prepared_checkpoint_path
            identity = inspect_pdf(
                workspace.pdf_path, adapter, config, run_id=run_id,
            )
            checkpoint = CheckpointStore(checkpoint_path, identity)
            prior_progress = {} if request.start_new_run else (store.read("progress.json") or {})
            for page_number in pages:
                if page_number in retry_pages:
                    prior_progress[str(page_number)] = "pending"
                else:
                    prior_progress.setdefault(str(page_number), "pending")
            store.write("progress.json", prior_progress)

            async def execute():
                cancel_event = asyncio.Event()
                cancellation.bind(asyncio.get_running_loop(), cancel_event)

                async def on_page(event):
                    prior_progress[str(event.page_number)] = event.state
                    store.write("progress.json", prior_progress)
                    safe_message = f"Страница {event.page_number}: {event.state}"
                    finished_selected = sum(
                        prior_progress.get(str(page_number))
                        in {"completed", "incomplete", "failed", "unknown_outcome"}
                        for page_number in pages
                    )
                    progress(finished_selected, len(pages), safe_message)

                orchestrator = PageOrchestrator(
                    adapter, FitZPageRenderer(), config, checkpoint, progress=on_page,
                )
                return await orchestrator.run(
                    workspace.pdf_path,
                    cancel_event=cancel_event,
                    retry_pages=retry_pages,
                    selected_pages=set(pages),
                )

            report = asyncio.run(execute())
            _publish_ai_first_report(document_id, store, report)
            counts = _ai_first_page_counts(report.draft)
            return {
                "workflow": "ai_first",
                "mode": request.mode,
                "status": report.status,
                "completed_pages": sum(page.state == "completed" for page in report.pages),
                "total_pages": report.expected_page_count,
                "counts": counts,
                "cost_rub": str(report.actual_cost_rub) if report.actual_cost_rub is not None else None,
                "billing": "synthetic_no_billing" if request.mode == "fake" else "usage_based_estimate",
            }
        except Exception as exc:
            safe_code = getattr(exc, "code", None) or getattr(exc, "safe_code", None)
            if safe_code is None and isinstance(exc, RuntimeError):
                candidate = str(exc)
                safe_code = candidate if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", candidate) else None
            if not isinstance(safe_code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", safe_code):
                safe_code = "ai_first_processing_failed"
            raise _AIFirstJobFailure(safe_code) from None

    try:
        job = _submit_document_job(
            document_id,
            run,
            kind="ai_first_recognition",
            owner_id=_job_owner_id(user),
            dedupe_key=None,
        )
    except HTTPException:
        raise
    with _ai_first_cancel_lock:
        _ai_first_cancel_signals[job.id] = cancellation
        while len(_ai_first_cancel_signals) > 256:
            _ai_first_cancel_signals.pop(next(iter(_ai_first_cancel_signals)))
    return job.public()


@app.post("/api/jobs/{job_id}/cancel", dependencies=[Depends(require_authenticated), Depends(require_ai_first_enabled)])
async def cancel_ai_first_job(job_id: str, user: CurrentUser = Depends(require_authenticated)):
    runtime = _active_durable_runtime()
    if runtime is not None and job_id.startswith("dj_"):
        from averon_import.services.ai_first.coordination_contracts import CoordinationError
        try:
            return await runtime.cancel(job_id, owner_id=_job_owner_id(user))
        except CoordinationError as exc:
            if exc.code in {"durable_job_not_found", "document_authorization_mismatch"}:
                raise HTTPException(404, detail={"code": "JOB_NOT_FOUND", "message": "Задание не найдено"}) from None
            raise HTTPException(409, detail={"code": exc.code}) from None
    try:
        job = job_service.get(job_id, owner_id=_job_owner_id(user))
    except KeyError as exc:
        raise HTTPException(404, detail={"code": "JOB_NOT_FOUND", "message": "Задание не найдено"}) from exc
    if job.kind != "ai_first_recognition":
        raise HTTPException(409, "Отменять через этот маршрут можно только AI-first распознавание.")
    if not job.active:
        return {"cancel_requested": False, "status": job.status}
    with _ai_first_cancel_lock:
        signal = _ai_first_cancel_signals.get(job_id)
    if signal is None:
        raise HTTPException(409, "Сигнал отмены недоступен; текущее задание не изменено.")
    signal.request()
    return {"cancel_requested": True, "status": job.status}


@app.get(
    "/api/documents/{document_id}/ai-first",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def get_ai_first_state(document_id: str, user: CurrentUser = Depends(require_authenticated)):
    try:
        workspace = workspace_service.get(document_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    with document_mutation_locks.for_document(document_id):
        store, draft, review, report = _ai_first_read_state(workspace)
        progress_state = store.read("progress.json") or {}
        runtime = _active_durable_runtime()
        if runtime is not None:
            durable_progress = runtime.progress(document_id, owner_id=_job_owner_id(user))
            if durable_progress is not None:
                progress_state = durable_progress
        editor = store.read("editor-draft.json")
        token = review_token(draft, review, editor)
    try:
        if current_editor(draft, editor)["stale"]:
            raise AIReviewError("editor_draft_revision_mismatch")
        assert_review_ready_for_export(draft, export_review(draft, review, editor))
        guard = {"ready": True, "code": None}
    except AIReviewError as exc:
        guard = {"ready": False, "code": str(exc)}
    latest_pages = report.get("pages", []) if isinstance(report, dict) else []
    return {
        "draft": draft.model_dump(mode="json"),
        "review": review.model_dump(mode="json"),
        "editor_draft": current_editor(draft, editor),
        "review_token": token,
        "workspace_document_id": document_id,
        "progress": progress_state,
        "pages": [
            {
                "page_number": item.get("page_number"),
                "state": item.get("state"),
                "safe_error_code": ((item.get("attempts") or [{}])[-1] or {}).get("safe_error_code"),
            }
            for item in latest_pages if isinstance(item, dict)
        ],
        "status": report.get("status") if isinstance(report, dict) else None,
        "mode": report.get("adapter", {}).get("model_id") if isinstance(report, dict) else None,
        "review_ready_for_guard": guard,
    }


@app.get(
    "/api/documents/{document_id}/ai-first/progress",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def get_ai_first_progress(document_id: str, user: CurrentUser = Depends(require_authenticated)):
    try:
        workspace = workspace_service.get(document_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    runtime = _active_durable_runtime()
    if runtime is not None:
        from averon_import.services.ai_first.coordination_contracts import CoordinationError
        try:
            progress = runtime.progress(document_id, owner_id=_job_owner_id(user))
        except CoordinationError as exc:
            if exc.code in {"durable_job_not_found", "document_authorization_mismatch"}:
                raise HTTPException(404, "Документ не найден") from None
            raise HTTPException(409, detail={"code": exc.code}) from None
        if progress is not None:
            return {"progress": progress}
    if not (workspace.root / "ai_first").exists():
        return {"progress": {}}
    return {"progress": AIWorkspaceStore(workspace.root).read("progress.json") or {}}


def _mutate_ai_first_state(document_id: str, operation, *, request=None, bulk_reviewer_id=None):
    try:
        workspace = workspace_service.get(document_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    with document_mutation_locks.for_document(document_id):
        store, draft, review, _report = _ai_first_read_state(workspace)
        editor = store.read("editor-draft.json")
        if isinstance(request, BulkReviewRequest):
            try:
                return execute_bulk_review(store, draft, review, editor, request, bulk_reviewer_id)
            except AIReviewError as exc:
                raise HTTPException(409, detail={"code": str(exc), "record_id": getattr(exc, "record_id", None),
                    "message": "Пакет не применён. Обновите проверку и устраните замечания перед повторным действием."}) from None
        if request is not None and request.review_token is not None and request.review_token != review_token(draft, review, editor):
            raise HTTPException(409, detail={"code": "review_revision_conflict", "message": "Проверка изменена в другом окне. Правки оставлены на экране; обновите состояние перед повторным сохранением."})
        try:
            updated = operation(draft, review)
        except AIReviewError as exc:
            raise HTTPException(409, detail={"code": str(exc), "message": "Действие не применено; состояние проверки осталось без изменений."}) from None
        state_writes = {"review.json": updated.model_dump(mode="json")}
        if request is not None and editor is not None:
            ids = [request.record_id] if hasattr(request, "record_id") else getattr(request, "record_ids", [])
            editor = consume_editor(editor,
                values=ids if isinstance(request, (AIFirstRowDecisionRequest, AIFirstBulkConfirmRequest)) else (),
                roles=ids if isinstance(request, (AIFirstRowRoleRequest, AIFirstBulkRoleRequest)) else (),
                issue_id=getattr(request, "issue_id", None), add_row=isinstance(request, AIFirstAddRowRequest))
            state_writes["editor-draft.json"] = editor
        store.write_many(state_writes)
        return {"review": updated.model_dump(mode="json")}


def _publish_ai_first_report(document_id: str, store: AIWorkspaceStore, report, *, progress=None,
                             projection=None):
    """Publish extraction and its reconciled review state as one document mutation."""
    with document_mutation_locks.for_document(document_id):
        old_draft_data = store.read("transcription.json")
        old_review_data = store.read("review.json")
        if old_draft_data is None or old_review_data is None:
            review = new_review_state(report.draft)
        else:
            old_draft = AIDocumentDraft.model_validate(old_draft_data)
            old_review = AIReviewState.model_validate_json(json.dumps(old_review_data, ensure_ascii=False))
            review = reconcile_reprocessed_pages(old_draft, report.draft, old_review)
        writes = {}
        desired = {
            "transcription.json": report.draft.model_dump(mode="json"),
            "review.json": review.model_dump(mode="json"),
        }
        if progress is not None:
            desired["progress.json"] = progress
        editor = store.read("editor-draft.json")
        if editor is not None and current_editor(report.draft, editor)["stale"]:
            # History remains private and recoverable; old buffers cannot apply
            # silently to rows from a different extraction revision.
            desired["editor-draft.json"] = {**editor, "revision": editor["revision"] + 1,
                "source_document_id": report.draft.source_document_id,
                "draft_revision_id": report.draft.revision_id, "edits": EditorEdits().model_dump()}
        report_data = report.model_dump(
            mode="json", exclude={"draft": True, "pages": {"__all__": {"extraction"}}},
        )
        if projection is not None:
            report_data["durable_projection"] = projection
        desired["report.json"] = report_data
        for name, payload in desired.items():
            if store.read(name) != payload:
                writes[name] = payload
        if writes:
            store.write_many(writes)


@app.post(
    "/api/documents/{document_id}/ai-first/review/row",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def decide_ai_first_row(document_id: str, request: AIFirstRowDecisionRequest, user: CurrentUser = Depends(require_authenticated)):
    try:
        return _mutate_ai_first_state(document_id, lambda draft, state: record_row_decision(
            draft, state, request.record_id, disposition=request.disposition,
            reviewer_id=_job_owner_id(user), values=dict(request.values), human_confirmed=request.confirmed,
        ), request=request)
    except HTTPException:
        raise


@app.post(
    "/api/documents/{document_id}/ai-first/review/row-role",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def classify_ai_first_row_role(document_id: str, request: AIFirstRowRoleRequest, user: CurrentUser = Depends(require_authenticated)):
    return _mutate_ai_first_state(document_id, lambda draft, state: record_row_role_classification(
        draft, state, request.record_id, role=request.role,
        parent_record_id=request.parent_record_id, reviewer_id=_job_owner_id(user),
    ), request=request)


@app.post(
    "/api/documents/{document_id}/ai-first/review/bulk-role-decision",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def bulk_decide_ai_first_rows(document_id: str, request: BulkReviewRequest, user: CurrentUser = Depends(require_authenticated)):
    return _mutate_ai_first_state(document_id, None, request=request, bulk_reviewer_id=_job_owner_id(user))


@app.post(
    "/api/documents/{document_id}/ai-first/review/bulk-confirm",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def bulk_confirm_ai_first_rows(document_id: str, request: AIFirstBulkConfirmRequest, user: CurrentUser = Depends(require_authenticated)):
    if len(set(request.record_ids)) != len(request.record_ids):
        raise HTTPException(400, "В списке есть повторяющиеся строки.")
    def apply(draft, state):
        assert_no_open_review_conflicts(draft, state, request.record_ids)
        current = state
        for record_id in request.record_ids:
            current = record_row_decision(
                draft, current, record_id, disposition="confirmed", reviewer_id=_job_owner_id(user),
            )
        return current
    return _mutate_ai_first_state(document_id, apply, request=request)


@app.post(
    "/api/documents/{document_id}/ai-first/review/bulk-role",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def bulk_classify_ai_first_rows(document_id: str, request: AIFirstBulkRoleRequest, user: CurrentUser = Depends(require_authenticated)):
    if len(set(request.record_ids)) != len(request.record_ids):
        raise HTTPException(400, "В списке есть повторяющиеся строки.")
    def apply(draft, state):
        assert_no_open_review_conflicts(draft, state, request.record_ids)
        current = state
        for record_id in request.record_ids:
            current = record_row_role_classification(
                draft, current, record_id, role=request.role, reviewer_id=_job_owner_id(user),
            )
        return current
    return _mutate_ai_first_state(document_id, apply, request=request)


@app.post(
    "/api/documents/{document_id}/ai-first/review/add-row",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def add_ai_first_row(document_id: str, request: AIFirstAddRowRequest, user: CurrentUser = Depends(require_authenticated)):
    if not request.values or not any(value.strip() for value in request.values.values()):
        raise HTTPException(400, "Заполните хотя бы одну ячейку ручной позиции.")
    return _mutate_ai_first_state(document_id, lambda draft, state: record_structure_change(
        draft, state, action="add_row", source_record_ids=[], result_rows=[dict(request.values)],
        reviewer_id=_job_owner_id(user), page_number=request.page_number,
    ), request=request)


@app.post(
    "/api/documents/{document_id}/ai-first/review/complete-page",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def confirm_ai_first_page(document_id: str, request: AIFirstPageRequest, user: CurrentUser = Depends(require_authenticated)):
    def apply(draft, state):
        page = next((page for page in draft.pages if page.page_number == request.page_number), None)
        if page is None or page.status not in {"extracted", "no_specification"}:
            raise AIReviewError("page_processing_incomplete")
        return confirm_page_complete(draft, state, request.page_number, reviewer_id=_job_owner_id(user))
    return _mutate_ai_first_state(document_id, apply, request=request)


@app.post(
    "/api/documents/{document_id}/ai-first/review/resolve-issue",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def resolve_ai_first_issue(document_id: str, request: AIFirstResolveIssueRequest, user: CurrentUser = Depends(require_authenticated)):
    return _mutate_ai_first_state(document_id, lambda draft, state: resolve_review_issue(
        draft, state, request.issue_id, reviewer_id=_job_owner_id(user), detail=request.detail,
    ), request=request)


@app.post(
    "/api/documents/{document_id}/ai-first/review/save",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def save_ai_first_review(document_id: str, request: AIFirstSaveDraftRequest | None = None, user: CurrentUser = Depends(require_authenticated)):
    try:
        workspace = workspace_service.get(document_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    with document_mutation_locks.for_document(document_id):
        store, draft, review, report = _ai_first_read_state(workspace)
        editor = store.read("editor-draft.json")
        if request is not None:
            try:
                editor = save_editor(draft, review, editor, request.edits,
                    expected_token=request.review_token, reviewer_id=_job_owner_id(user))
            except DraftEditError as exc:
                raise HTTPException(409, detail={"code": str(exc), "record_id": exc.record_id,
                    "message": "Черновик не сохранён: состояние изменилось или поле больше не относится к текущей строке. Введённые правки оставлены на экране."}) from None
            store.write("editor-draft.json", editor)
    return {"saved": True, "history_events": len(review.history),
            "editor_draft": current_editor(draft, editor), "review_token": review_token(draft, review, editor)}


@app.post(
    "/api/documents/{document_id}/ai-first/pilot-export",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def export_ai_first_pilot(document_id: str, request: AIFirstPilotExportRequest):
    """Download a test-marked workbook from the saved local Human Review ledger."""
    try:
        workspace = workspace_service.get(document_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    with document_mutation_locks.for_document(document_id):
        _store, draft, review, report = _ai_first_read_state(workspace)
        editor = _store.read("editor-draft.json")
        if current_editor(draft, editor)["stale"]:
            raise HTTPException(409, "Черновик относится к прежнему распознаванию. Откройте актуальный запуск перед выгрузкой.")
        review = export_review(draft, review, editor)
        report = {**report, "saved_editor_draft": editor_export_snapshot(draft, review, editor, request.page_numbers)}
        metadata = workspace_service.read_json(workspace.metadata_path) or {}
        document_name = str(metadata.get("filename") or "document.pdf")
        try:
            content = build_ai_first_pilot_xlsx(
                draft, review, report, page_numbers=request.page_numbers,
                document_name=document_name,
            )
        except PilotExportError as exc:
            code = str(exc)
            if code in {"export_cell_limit_exceeded", "export_long_text_overflow_exceeded"}:
                message = "Файл не создан: текст исходного документа превышает ограничение Excel. Данные не изменены; обратитесь к администратору для диагностической выгрузки."
            elif code == "no_verified_positions":
                message = "Файл не создан: нет самостоятельных позиций, прошедших проверку. Все исходные строки сохранены."
            else:
                message = "Тестовую выгрузку не удалось подготовить. Проверьте выбранные страницы и сохранённые решения."
            raise HTTPException(
                409,
                detail={"code": code, "message": message},
            ) from None
    filename = f"Averon_AI-first_TEST_{workspace.document_id[:8]}.xlsx"
    return Response(
        content=content,
        media_type=AI_FIRST_PILOT_XLSX_MIME,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post(
    "/api/documents/{document_id}/ai-first/pilot-export/preview",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def preview_ai_first_pilot(document_id: str, request: AIFirstPilotExportRequest):
    """Return content-free pilot counts using the same backend admission rules as XLSX."""
    try:
        workspace = workspace_service.get(document_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    with document_mutation_locks.for_document(document_id):
        _store, draft, review, report = _ai_first_read_state(workspace)
        editor = _store.read("editor-draft.json")
        if current_editor(draft, editor)["stale"]:
            raise HTTPException(409, "Черновик относится к прежнему распознаванию. Откройте актуальный запуск перед выгрузкой.")
        review = export_review(draft, review, editor)
        metadata = workspace_service.read_json(workspace.metadata_path) or {}
        try:
            return preview_ai_first_pilot_export(
                draft, review, report, page_numbers=request.page_numbers,
                document_name=str(metadata.get("filename") or "document.pdf"),
            )
        except PilotExportError as exc:
            raise HTTPException(
                409,
                detail={"code": str(exc), "message": "Тестовую выгрузку не удалось проверить. Перепроверьте выбранные страницы."},
            ) from None


@app.post(
    "/api/admin/documents/{document_id}/ai-first/diagnostic-export",
    dependencies=[Depends(require_admin), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def export_ai_first_diagnostic(document_id: str, request: AIFirstPilotExportRequest):
    """Administrator-only loss-preserving diagnostic export of one saved snapshot."""
    try:
        workspace = workspace_service.get(document_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    with document_mutation_locks.for_document(document_id):
        store, draft, review, report = _ai_first_read_state(workspace)
        editor = store.read("editor-draft.json")
        if current_editor(draft, editor)["stale"]:
            raise HTTPException(409, "Черновик относится к прежнему распознаванию. Откройте актуальный запуск перед диагностикой.")
        review = export_review(draft, review, editor)
        report = {**report, "saved_editor_draft": editor_export_snapshot(draft, review, editor, request.page_numbers)}
        metadata = workspace_service.read_json(workspace.metadata_path) or {}
        try:
            content = build_ai_first_diagnostic_xlsx(
                draft, review, report, page_numbers=request.page_numbers,
                document_name=str(metadata.get("filename") or "document.pdf"),
            )
        except PilotExportError as exc:
            raise HTTPException(409, detail={"code": str(exc), "message": "Диагностическую выгрузку не удалось подготовить."}) from None
    filename = f"Averon_AI-first_DIAGNOSTIC_{workspace.document_id[:8]}.xlsx"
    return Response(
        content=content,
        media_type=AI_FIRST_PILOT_XLSX_MIME,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get(
    "/api/documents/{document_id}/ai-first/locator",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity), Depends(require_ai_first_enabled)],
)
def locate_ai_first_row(document_id: str, record_id: str = Query(min_length=1, max_length=256), cell_index: int | None = Query(default=None, ge=0, le=63)):
    """Resolve only unique exact text-layer matches; never returns document text."""
    try:
        workspace = workspace_service.get(document_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    with document_mutation_locks.for_document(document_id):
        _store, draft, _review, _report = _ai_first_read_state(workspace)
        return locate_ai_first_pdf_bbox(
            workspace.pdf_path, draft, record_id, cell_index=cell_index,
        )


@app.get(
    "/api/documents/{document_id}/results",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity)],
)
def get_results(document_id: str):
    try:
        workspace = workspace_service.get(document_id)
        with document_mutation_locks.for_document(document_id):
            result = workspace_service.read_json(workspace.result_path)
            if not result:
                raise HTTPException(404, "Результат распознавания отсутствует")
            result, _recovered = _reconcile_review_projection_locked(workspace, result)
            return result
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    except ReviewDecisionLedgerCorrupt as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, ValueError, TypeError) as exc:
        raise HTTPException(
            409,
            "Сохранённый результат повреждён. Повторите распознавание документа.",
        ) from exc


def _restore_server_owned_review_state(
    requested_rows: list[dict[str, Any]], canonical_rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Keep OCR evidence and human audit state server-owned across row saves."""
    canonical_by_id = {
        str(row.get("id")): row
        for row in canonical_rows
        if row.get("id") is not None
    }
    if len(requested_rows) != len(canonical_rows):
        raise HTTPException(409, "Набор строк изменился. Обновите результат документа.")

    evidence_fields = (
        "id",
        "page",
        "physical_row_refs",
        "ocr_metadata",
        "value_candidates",
        "review_reasons",
        "review_reason",
        "critical_blockers",
        "critical_fields",
        "secondary_conflict_fields",
        "human_verified_fields",
        "human_verified_field_values",
        "human_confirmed_absent_fields",
        "human_rejected_candidates",
        "human_verified_relations",
        "human_review",
        "verification_state",
        "semantic_authoritative",
        "semantic_required_critical_fields",
        "semantic_structural_impact",
        "semantic_review",
        "semantic_state",
    )
    editable_fields = (
        "position",
        "name",
        "type_mark",
        "code",
        "manufacturer",
        "unit",
        "quantity",
        "mass",
        "note",
        "section",
        "system",
    )
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for submitted in requested_rows:
        row_id = str(submitted.get("id") or "")
        canonical = canonical_by_id.get(row_id)
        if canonical is None or row_id in seen:
            raise HTTPException(409, "Строка больше не соответствует сохранённому результату.")
        seen.add(row_id)
        row = dict(submitted)
        for key in evidence_fields:
            if key in canonical:
                canonical_value = canonical[key]
                if key == "human_confirmed_absent_fields" and isinstance(canonical_value, dict):
                    canonical_value = {
                        field: dict(record) if isinstance(record, dict) else record
                        for field, record in canonical_value.items()
                    }
                    submitted_absences = submitted.get(key)
                    if isinstance(submitted_absences, dict):
                        for field, record in canonical_value.items():
                            requested_record = submitted_absences.get(field)
                            if (
                                isinstance(record, dict)
                                and isinstance(requested_record, dict)
                                and requested_record.get("invalidated") is True
                                and requested_record.get("decision_key") == record.get("decision_key")
                                and requested_record.get("decision_id") == record.get("decision_id")
                                and requested_record.get("evidence_fingerprint") == record.get("evidence_fingerprint")
                            ):
                                record["invalidated"] = True
                row[key] = canonical_value
            else:
                row.pop(key, None)
        edited = list(canonical.get("edited_fields") or [])
        for key in editable_fields:
            if row.get(key) != canonical.get(key) and key not in edited:
                edited.append(key)
        row["edited_fields"] = edited
        if critical_blockers_for_row(canonical):
            # A client status/type edit cannot turn a blocked OCR row into a
            # verified or non-output row and thereby bypass strict export.
            row["row_type"] = canonical.get("row_type")
            row["status"] = "review"
        result.append(row)
    if seen != set(canonical_by_id):
        raise HTTPException(409, "Набор строк изменился. Обновите результат документа.")
    return result


@app.put(
    "/api/documents/{document_id}/results",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity)],
)
def save_results(document_id: str, request: SaveRowsRequest):
    try:
        workspace = workspace_service.get(document_id)
        with document_mutation_locks.for_document(document_id):
            existing = workspace_service.read_json(workspace.result_path, default={})
            if not existing:
                raise HTTPException(404, "Результат распознавания отсутствует")
            current_revision = _result_revision(existing)
            if request.expected_revision != current_revision:
                raise HTTPException(409, "Документ изменён. Обновите данные перед сохранением.")
            existing["rows"] = refresh_rows(
                _restore_server_owned_review_state(
                    request.rows,
                    existing.get("rows") or [],
                )
            )
            store = ReviewDecisionStore(workspace.review_decisions_path)
            decisions, ledger_revision = store.load_snapshot()
            existing = human_review_service.apply_saved_decisions(
                existing,
                decisions,
                _source_fingerprint(workspace),
            )
            rows = existing.get("rows") or []
            existing["summary"] = recognition_service._summary(
                rows, existing.get("errors", [])
            )
            existing["review_ledger_revision"] = ledger_revision
            existing["review_projection_version"] = REVIEW_PROJECTION_VERSION
            existing["revision"] = current_revision + 1
            workspace_service.write_json(workspace.result_path, existing)
            return {
                "saved": True,
                "revision": existing["revision"],
                "summary": existing["summary"],
                "result": existing,
            }
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    except ReviewDecisionLedgerCorrupt as exc:
        raise HTTPException(409, str(exc)) from exc


def safe_filename(value: str) -> str:
    value = Path(value or "averon_import.xlsx").name
    value = re.sub(r"[^\w\-. ()А-Яа-яЁё]", "_", value)
    if not value.lower().endswith(".xlsx"):
        value += ".xlsx"
    return value[:160]


def review_export_filename(value: str) -> str:
    filename = safe_filename(value)
    path = Path(filename)
    if path.stem.lower().endswith("_review"):
        return filename
    return safe_filename(f"{path.stem}_review.xlsx")


def _safe_document_snapshot_metadata(workspace) -> dict[str, Any]:
    try:
        metadata = workspace_service.read_json(workspace.metadata_path, default={})
    except (OSError, ValueError, TypeError):
        metadata = {}
    metadata = metadata if isinstance(metadata, dict) else {}
    filename = Path(str(metadata.get("filename") or "document.pdf")).name
    if not filename.lower().endswith(".pdf"):
        filename = "document.pdf"
    try:
        page_count = max(0, int(metadata.get("page_count") or 0))
    except (TypeError, ValueError):
        page_count = 0
    try:
        size = max(0, int(metadata.get("size") or 0))
    except (TypeError, ValueError):
        size = 0
    return {
        "filename": filename,
        "title": str(metadata.get("title") or Path(filename).stem)[:500],
        "page_count": page_count,
        "size": size,
    }


def _safe_export_validation_message(error: ValueError) -> str:
    message = str(error).strip()
    if not message or len(message) > 500 or re.search(r"(?:[A-Za-z]:[\\/]|\\\\|/)", message):
        return "Не удалось выполнить проверку экспорта."
    return message


def _best_effort_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.exception("Unable to clean up temporary export artifact")


def _export_error_response(
    *,
    status_code: int,
    error_code: str,
    message: str,
    incident_id: str | None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "detail": message,
            "error": {
                "code": error_code,
                "incident_id": incident_id,
                "reportable": incident_id is not None,
            },
        },
    )


def _record_export_incident(
    *,
    document_id: str,
    user: CurrentUser,
    request: ExportRequest,
    workspace,
    stored_result: dict[str, Any],
    resolved_filename: str,
    error_code: str,
    public_message: str,
    http_status: int,
) -> str | None:
    try:
        incident = support_repository.create_export_incident(
            document_id=document_id,
            username=user.username,
            role=user.role.value,
            app_version=APP_VERSION,
            export_kind="review" if request.review_export else "production",
            requested_filename=safe_filename(request.filename),
            row_count=len(request.rows),
            document=_safe_document_snapshot_metadata(workspace),
            export_request=request.model_dump(mode="json"),
            page_statuses=stored_result.get("page_statuses") or {},
            result_summary=stored_result.get("summary") or {},
            resolved_filename=resolved_filename,
            error_code=error_code,
            public_message=public_message,
            http_status=http_status,
        )
        return str(incident["incident_id"])
    except Exception:
        logger.exception("Unable to persist export failure incident for document %s", document_id)
        return None


@app.post(
    "/api/documents/{document_id}/export",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity)],
)
def export(
    document_id: str,
    request: ExportRequest,
    user: CurrentUser = Depends(require_authenticated),
):
    try:
        workspace = workspace_service.get(document_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc

    try:
        with document_mutation_locks.for_document(document_id):
            stored_result = workspace_service.read_json(workspace.result_path, default={})
            if not isinstance(stored_result, dict) or not stored_result:
                raise HTTPException(404, "Результат распознавания отсутствует")
            # Export requires audit integrity even when the result and revision
            # marker agree. Validate the complete persisted ledger before taking
            # the revision-fenced snapshot; malformed history must fail closed.
            ledger_snapshot = ReviewDecisionStore(
                workspace.review_decisions_path
            ).load_snapshot()
            stored_result, _recovered = _reconcile_review_projection_locked(
                workspace, stored_result, ledger_snapshot=ledger_snapshot
            )
            current_revision = _result_revision(stored_result)
            if request.expected_revision != current_revision:
                raise HTTPException(
                    409,
                    "Документ изменён. Обновите данные перед экспортом.",
                )
            page_statuses = stored_result.get("page_statuses") or {}
            # Production exports always use canonical saved rows. Review exports
            # intentionally preserve the browser's inspection snapshot, including
            # unsaved edits, while fencing it to the current document revision.
            export_rows = (
                request.rows
                if request.review_export
                else stored_result.get("rows") or []
            )
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    except ReviewDecisionLedgerCorrupt as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, ValueError, TypeError) as exc:
        raise HTTPException(
            409,
            "Не удалось проверить сохранённое состояние документа перед экспортом.",
        ) from exc

    filename = (
        review_export_filename(request.filename)
        if request.review_export
        else safe_filename(request.filename)
    )
    output: Path | None = None
    temporary_output: Path | None = None
    try:
        output = workspace.exports_dir / filename
        file_descriptor, temporary_name = tempfile.mkstemp(
            prefix=".averon-export-",
            suffix=".tmp",
            dir=workspace.exports_dir,
        )
        os.close(file_descriptor)
        temporary_output = Path(temporary_name)
        export_service.export(
            rows=export_rows,
            columns=request.columns,
            output_path=temporary_output,
            sheet_name=request.sheet_name,
            include_headers=request.include_headers,
            only_exportable=request.only_exportable,
            page_statuses=page_statuses,
            review_export=request.review_export,
            enforce_safety=not request.review_export,
        )
        os.replace(temporary_output, output)
        temporary_output = None
    except HTTPException:
        raise
    except ValueError as exc:
        public_message = _safe_export_validation_message(exc)
        incident_id = _record_export_incident(
            document_id=document_id,
            user=user,
            request=request,
            workspace=workspace,
            stored_result=stored_result,
            resolved_filename=filename,
            error_code="EXPORT_VALIDATION_FAILED",
            public_message=public_message,
            http_status=400,
        )
        return _export_error_response(
            status_code=400,
            error_code="EXPORT_VALIDATION_FAILED",
            message=public_message,
            incident_id=incident_id,
        )
    except Exception:
        logger.exception("Unexpected export failure for document %s", document_id)
        public_message = "Не удалось сформировать Excel."
        incident_id = _record_export_incident(
            document_id=document_id,
            user=user,
            request=request,
            workspace=workspace,
            stored_result=stored_result,
            resolved_filename=filename,
            error_code="EXPORT_FAILED",
            public_message=public_message,
            http_status=500,
        )
        return _export_error_response(
            status_code=500,
            error_code="EXPORT_FAILED",
            message=public_message,
            incident_id=incident_id,
        )
    finally:
        if temporary_output is not None:
            _best_effort_unlink(temporary_output)
    return document_file_response(
        document_id,
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=filename,
    )


class SupportReportCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    incident_id: str = Field(min_length=1, max_length=128)
    reporter_fio: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=5000)

    @model_validator(mode="after")
    def normalize_text(self):
        self.incident_id = self.incident_id.strip()
        self.reporter_fio = self.reporter_fio.strip()
        self.description = self.description.strip()
        if len(self.reporter_fio) < 3:
            raise ValueError("ФИО должно содержать не менее 3 символов")
        if len(self.description) < 20:
            raise ValueError("Описание должно содержать не менее 20 символов")
        return self


class SupportReportStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["OPEN", "IN_PROGRESS", "RESOLVED"]
    version: int = Field(ge=1)


class SupportIncidentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str = Field(min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")
    stage: Literal["document", "pages", "recognition", "review", "export"]


def _document_available(document_id: str) -> bool:
    try:
        return workspace_service.get(document_id).root.is_dir()
    except FileNotFoundError:
        return False


def _public_support_report(report: dict[str, Any]) -> dict[str, Any]:
    incident_id = str(report["incident_id"])
    incident = {
        "incident_id": incident_id,
        "document_id": report["document_id"],
        "created_at": report["incident_created_at"],
        "username": report["username"],
        "role": report["role"],
        "incident_kind": report["incident_kind"],
        "stage": report["stage"],
        "error_code": report["error_code"],
        "public_message": report["public_message"],
        "http_status": report["http_status"],
        "app_version": report["app_version"],
        "export_kind": report["export_kind"],
        "requested_filename": report["requested_filename"],
        "row_count": report["row_count"],
        "snapshot_sha256": report["snapshot_sha256"],
        "document_available": _document_available(str(report["document_id"])),
    }
    return {
        "report_id": report["report_id"],
        "incident_id": incident_id,
        "reporter_fio": report["reporter_fio"],
        "description": report.get("description"),
        "status": report["status"],
        "created_at": report["created_at"],
        "updated_at": report["updated_at"],
        "version": report["version"],
        "incident": incident,
    }


def _public_support_summary(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "report_id": report["report_id"],
        "incident_id": report["incident_id"],
        "reporter_fio": report["reporter_fio"],
        "status": report["status"],
        "created_at": report["created_at"],
        "updated_at": report["updated_at"],
        "version": report["version"],
        "document_id": report["document_id"],
        "username": report["username"],
        "incident_kind": report["incident_kind"],
        "error_code": report["error_code"],
        "public_message": report["public_message"],
        "row_count": report["row_count"],
    }


@app.post("/api/support/incidents", dependencies=[Depends(require_authenticated)])
def create_support_incident(
    request: SupportIncidentCreateRequest,
    user: CurrentUser = Depends(require_authenticated),
):
    try:
        with document_activity_registry.lease(request.document_id):
            workspace = workspace_service.get(request.document_id)
            if not workspace.root.is_dir():
                raise FileNotFoundError(request.document_id)

            try:
                stored_result = workspace_service.read_json(workspace.result_path, default={})
            except (OSError, ValueError, TypeError):
                stored_result = {}
            stored_result = stored_result if isinstance(stored_result, dict) else {}
            rows = stored_result.get("rows")
            page_statuses = stored_result.get("page_statuses")
            result_summary = stored_result.get("summary")
            rows = rows if isinstance(rows, list) else []
            page_statuses = page_statuses if isinstance(page_statuses, (dict, list)) else {}
            result_summary = result_summary if isinstance(result_summary, dict) else {}

            try:
                incident = support_repository.create_user_reported_incident(
                    document_id=request.document_id,
                    username=user.username,
                    role=user.role.value,
                    app_version=APP_VERSION,
                    stage=request.stage,
                    document=_safe_document_snapshot_metadata(workspace),
                    rows=rows,
                    page_statuses=page_statuses,
                    result_summary=result_summary,
                )
            except Exception as exc:
                logger.exception("Unable to persist user-reported support incident")
                raise HTTPException(500, "Не удалось сохранить контекст обращения") from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    return {
        "incident_id": incident["incident_id"],
        "incident_kind": INCIDENT_KIND_USER_REPORTED,
    }


@app.post("/api/support/reports", dependencies=[Depends(require_authenticated)])
def create_support_report(
    request: SupportReportCreateRequest,
    user: CurrentUser = Depends(require_authenticated),
):
    try:
        report = support_repository.create_report(
            incident_id=request.incident_id,
            reporter_fio=request.reporter_fio,
            description=request.description,
            username=user.username,
        )
    except IncidentNotFound as exc:
        raise HTTPException(404, "Инцидент не найден") from exc
    except ReportForbidden as exc:
        raise HTTPException(403, "Недостаточно прав для этого инцидента") from exc
    except DuplicateReport as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "Отчёт по этому инциденту уже существует",
                "error": {"code": "SUPPORT_REPORT_EXISTS", "report_id": exc.report_id},
            },
        )
    return _public_support_report(report)


@app.get("/api/admin/support/reports", dependencies=[Depends(require_admin)])
def list_support_reports(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(default=None),
):
    if status is not None and status not in REPORT_STATUSES:
        raise HTTPException(400, "Недопустимый статус отчёта")
    reports = support_repository.list_reports(limit=limit, offset=offset, status=status)
    return {
        "reports": [_public_support_summary(report) for report in reports],
        "limit": limit,
        "offset": offset,
        "status": status,
    }


@app.get("/api/admin/support/reports/{report_id}", dependencies=[Depends(require_admin)])
def get_support_report(report_id: str):
    try:
        return _public_support_report(support_repository.get_report(report_id))
    except ReportNotFound as exc:
        raise HTTPException(404, "Отчёт не найден") from exc


@app.get("/api/admin/support/reports/{report_id}/snapshot", dependencies=[Depends(require_admin)])
def get_support_snapshot(report_id: str):
    try:
        return support_repository.snapshot_for_report(report_id)
    except ReportNotFound as exc:
        raise HTTPException(404, "Отчёт не найден") from exc
    except SnapshotUnavailable as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "Снимок инцидента недоступен",
                "error": {"code": "SNAPSHOT_UNAVAILABLE"},
            },
        )


@app.patch("/api/admin/support/reports/{report_id}", dependencies=[Depends(require_admin)])
def update_support_report(report_id: str, request: SupportReportStatusRequest):
    try:
        report = support_repository.update_report_status(
            report_id=report_id,
            status=request.status,
            version=request.version,
        )
    except ReportNotFound as exc:
        raise HTTPException(404, "Отчёт не найден") from exc
    except StaleReport as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "Версия отчёта устарела",
                "error": {"code": "STALE_REPORT_VERSION"},
            },
        )
    return _public_support_report(report)


class SourcingRowRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    row: dict[str, Any]
    provider: str | None = None
    providers: list[StrictStr] | None = Field(default=None, max_length=3)
    limit: int = 20
    source_mode: SourcingSourceMode = SourcingSourceMode.PROVIDER_ONLY


class SourcingIntentRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    intent: ProductIntent
    provider: str | None = None
    limit: int = 20
    source_mode: SourcingSourceMode = SourcingSourceMode.PROVIDER_ONLY


class SourcingProjectRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    rows: list[dict[str, Any]]
    provider: str | None = None
    providers: list[StrictStr] | None = Field(default=None, max_length=3)
    limit: int = 20
    source_mode: SourcingSourceMode = SourcingSourceMode.PROVIDER_ONLY


class ManualTenderSourcingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_row_ids: list[StrictStr] = Field(min_length=1, max_length=500)
    source_mode: SourcingSourceMode
    provider: StrictStr | None = Field(default=None, min_length=1, max_length=100)
    providers: list[StrictStr] | None = Field(default=None, max_length=8)
    limit: StrictInt = Field(default=20, ge=1, le=100)

    @field_validator("source_row_ids")
    @classmethod
    def _validate_source_row_ids(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("source_row_ids must not contain duplicates")
        if any(not re.fullmatch(r"[a-f0-9]{32}", item) for item in value):
            raise ValueError("source_row_ids contains an invalid identifier")
        return value

    @field_validator("provider")
    @classmethod
    def _trim_provider(cls, value: str | None) -> str | None:
        if value is None:
            return None
        result = value.strip()
        if not result:
            raise ValueError("provider must not be blank")
        return result


class ManualTenderPriceExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_historical_prices: StrictBool = False
    historical_decision_confirmed: StrictBool = False
    allow_partial: StrictBool = False


class ManualTenderHistoryRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    history_item_id: StrictStr = Field(min_length=1, max_length=180)
    variant_id: StrictStr | None = Field(default=None, min_length=1, max_length=180)
    title: StrictStr | None = Field(default=None, min_length=1, max_length=500)
    article: StrictStr = Field(default="", max_length=180)
    manufacturer: StrictStr = Field(default="", max_length=180)
    characteristic: StrictStr = Field(default="", max_length=300)

    @model_validator(mode="after")
    def _validate_reference(self):
        if self.variant_id is None and self.title is None:
            raise ValueError("history reference requires a variant id or displayed identity fields")
        return self


class ManualTenderHistorySearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_row_id: StrictStr = Field(pattern=r"^[a-f0-9]{32}$")
    query: StrictStr = Field(min_length=2, max_length=200)
    limit: StrictInt = Field(default=20, ge=1, le=20)


class ManualTenderHistoryConfirmationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["CONFIRM_HISTORY_CANDIDATE"]
    source_row_id: StrictStr = Field(pattern=r"^[a-f0-9]{32}$")
    candidate_offer_id: StrictStr | None = Field(default=None, min_length=1, max_length=180)
    expected_revision: StrictInt = Field(ge=0)
    confirmation_mode: Literal["EXPLICIT_FUZZY_IDENTITY", "EXPLICIT_MANUAL_HISTORY_SEARCH"] | None = None
    explicit_identity_assertion: StrictBool | None = None
    manual_history_ref: ManualTenderHistoryRef | None = None
    source_unit_override: StrictStr | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def _validate_confirmation_mode(self):
        if self.confirmation_mode == "EXPLICIT_MANUAL_HISTORY_SEARCH":
            if self.candidate_offer_id is not None or self.manual_history_ref is None or self.explicit_identity_assertion is not True:
                raise ValueError("manual history confirmation requires only a stable item/variant reference and assertion")
        elif self.manual_history_ref is not None or self.candidate_offer_id is None:
            raise ValueError("existing history confirmation requires a candidate offer id")
        if self.source_unit_override is not None and self.confirmation_mode != "EXPLICIT_MANUAL_HISTORY_SEARCH":
            raise ValueError("source unit confirmation is only available for manual history selection")
        return self


class ManualTenderHistoryRevocationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["REVOKE_HISTORY_CONFIRMATION"]
    expected_revision: StrictInt = Field(ge=0)


def _tender_run_snapshot(tender_id: str, owner_id: str):
    path, metadata, lease = tender_repository.acquire_sourcing_workspace(tender_id, owner_id)
    return path, metadata, lease


def _tender_sourcing_integrity_fingerprint(metadata: dict[str, Any]) -> str:
    return stable_fingerprint({
        key: metadata.get(key)
        for key in (
            "rows", "mapping", "source_manifest", "logical_right_edge",
            "future_output_columns", "counts", "sheet_name", "header_row",
        )
    })


def _submit_manual_tender_sourcing(
    tender_id: str,
    request: ManualTenderSourcingRequest,
    user: CurrentUser,
) -> dict[str, Any]:
    tender_lease = history_lease = None
    repository = tender_repository
    run_store = tender_sourcing_runs
    try:
        workspace_path, metadata, tender_lease = repository.acquire_sourcing_workspace(tender_id, _tender_owner_key(user))
        selected_ids = list(request.source_row_ids)
        source_rows = metadata.get("rows")
        if not isinstance(source_rows, list):
            raise TenderWorkspaceError("Строки тендера повреждены.", 409, "TENDER_WORKSPACE_CORRUPT")
        rows_by_id = {
            str(row.get("source_row_id") or ""): row
            for row in source_rows if isinstance(row, dict)
        }
        if len(rows_by_id) != len(source_rows):
            raise TenderWorkspaceError("Строки тендера повреждены.", 409, "TENDER_WORKSPACE_CORRUPT")
        unknown = [row_id for row_id in selected_ids if row_id not in rows_by_id]
        if unknown:
            raise TenderWorkspaceError("Одна или несколько выбранных строк не найдены в тендере.", 400, "TENDER_SOURCE_ROW_UNKNOWN")
        non_items = [row_id for row_id in selected_ids if rows_by_id[row_id].get("row_type") != "item"]
        if non_items:
            raise TenderWorkspaceError("Можно выбрать только строки с позициями.", 400, "TENDER_SOURCE_ROW_NOT_ITEM")
        adapted_rows = TenderSourcingRowAdapter.selected_rows(source_rows, selected_ids)
        integrity_fingerprint = _tender_sourcing_integrity_fingerprint(metadata)

        with _sourcing_runtime_lock:
            runtime = sourcing_runtime
            service = sourcing_service if sourcing_service is not runtime.service else runtime.service
        try:
            service.provider(request.provider)
        except ValueError as exc:
            raise HTTPException(400, "Выбранный источник предложений недоступен.") from exc

        source_mode = SourcingSourceMode(request.source_mode)
        captured_history_version: str | None = None
        if source_mode != SourcingSourceMode.PROVIDER_ONLY:
            try:
                history_lease = one_c_history_activity.acquire_sourcing()
            except OneCHistoryActivityConflict as exc:
                raise _one_c_history_http_error(exc) from exc
            captured_history_version = one_c_history_repository.catalog_version()

        created_at = datetime.now(timezone.utc).isoformat()
        progress_state = {"current": 0, "total": len(adapted_rows)}

        def run(progress):
            durable = run_store.create_running(
                workspace_path, metadata,
                source_mode=source_mode.value,
                provider=request.provider,
                selected_ids=selected_ids,
                history_catalog_version=captured_history_version,
            )
            run_id = durable["run_id"]

            def tracked_progress(current: int, total: int, message: str) -> None:
                progress_state["current"] = current
                progress_state["total"] = total
                progress(current, total, message)

            try:
                current_metadata = repository.verify_sourcing_snapshot(
                    workspace_path, tender_id, _tender_owner_key(user),
                    source_sha256=str(metadata["source_sha256"]),
                    revision=int(metadata["revision"]),
                )
                if _tender_sourcing_integrity_fingerprint(current_metadata) != integrity_fingerprint:
                    raise TenderWorkspaceError(
                        "Данные тендера изменились до начала подбора.", 409, "TENDER_WORKSPACE_CHANGED",
                    )
                if source_mode == SourcingSourceMode.PROVIDER_ONLY:
                    result = service.search_project(
                        adapted_rows, provider_key=request.provider, limit=request.limit,
                        progress=tracked_progress, ai_rerank=False,
                    )
                else:
                    result = service.search_project_routed(
                        adapted_rows, source_mode=source_mode, provider_key=request.provider,
                        limit=request.limit, progress=tracked_progress, ai_rerank=False,
                    )
                    _assert_project_history_version(result, captured_history_version)

                payload = _sourcing_payload(result)
                if not isinstance(payload, dict):
                    raise TenderWorkspaceError("Результаты подбора имеют неверный формат.", 409, "TENDER_RESULT_INVALID")
                selected_sources = [rows_by_id[row_id] for row_id in selected_ids]
                projection = canonical_tender_projection(payload, selected_sources, selected_ids)
                summary = {
                    key: int(payload.get(key) or 0)
                    for key in (
                        "positions_total", "positions_processed", "positions_matched",
                        "positions_alternatives", "positions_review", "positions_without_offers",
                        "positions_history_matched", "positions_provider_matched",
                        "positions_fallback_called", "positions_history_review",
                        "positions_history_no_match", "positions_history_unavailable",
                    )
                }
                version = str(payload.get("catalog_version") or captured_history_version or "")[:120] or None
                run_store.complete(
                    workspace_path, run_id, summary=summary,
                    catalog_version=version,
                    history_catalog_version=captured_history_version,
                    rows=projection,
                )
                payload["run_id"] = run_id
                payload["tender_id"] = tender_id
                payload["run_created_at"] = created_at
                payload["run_completed_at"] = datetime.now(timezone.utc).isoformat()
                return payload
            except Exception as exc:
                code = "TENDER_RESULT_CORRELATION_FAILED" if getattr(exc, "code", "") == "TENDER_RESULT_CORRELATION_FAILED" else "SOURCING_FAILED"
                run_store.fail(
                    workspace_path, run_id, code=code,
                    progress_current=progress_state["current"], progress_total=progress_state["total"],
                )
                raise

        dedupe_key = stable_fingerprint({
            "kind": "manual_tender_sourcing",
            "tender_id": tender_id,
            "source_sha256": metadata["source_sha256"],
            "workspace_revision": int(metadata["revision"]),
            "source_row_ids": sorted(selected_ids),
            "source_mode": source_mode.value,
            "provider": request.provider,
            "limit": request.limit,
        })
        releases = [tender_lease.release]
        if history_lease is not None:
            releases.append(history_lease.release)
        try:
            job = job_service.submit(
                run, lane=SOURCING, kind="manual_tender_sourcing",
                owner_id=_job_owner_id(user), dedupe_key=dedupe_key,
                release_callbacks=releases,
            )
        except JobAdmissionError as exc:
            raise _job_admission_http_error(exc) from exc
        return job.public()
    except Exception as exc:
        if tender_lease is not None:
            tender_lease.release()
        if history_lease is not None:
            history_lease.release()
        if isinstance(exc, HTTPException):
            raise
        if isinstance(exc, (TenderWorkspaceError, TenderActivityConflict)):
            raise _tender_http_error(exc) from exc
        raise


_TENDER_PRIMARY_PROVIDER_LABELS = {
    "etm_ipro": "ЭТМ iPRO",
    "vseinstrumenti": "ВсеИнструменты.ru",
    "tstn": "ТЕХНОНИКОЛЬ",
}
_TENDER_PRIMARY_PROVIDER_DESCRIPTIONS = {
    "etm_ipro": "Каталог, цены и склады iPRO.",
    "vseinstrumenti": "Поиск по каталогу ВсеИнструменты.ru.",
    "tstn": "Локальный каталог; онлайн-поиск закрыт до отдельного разрешения.",
}
_TENDER_LEGACY_PROVIDER_LABELS = {"lemana_b2b": "Лемана ПРО"}
_TENDER_MULTI_PROVIDER_LABELS = {**_TENDER_PRIMARY_PROVIDER_LABELS, **_TENDER_LEGACY_PROVIDER_LABELS}
_TENDER_MULTI_PROVIDER_MIN = 1


def _available_tender_multi_provider_keys(runtime) -> tuple[str, ...]:
    """Return configured public tender providers without probing suppliers."""
    registered = set(runtime.execution_provider_keys)
    if TSTN_PUBLIC_LIVE_EXECUTION_ENABLED:
        preparation = getattr(runtime, "_tstn_runtime", None)
        if getattr(preparation, "adapter", None) is not None:
            registered.add("tstn")
    providers = getattr(runtime, "providers", {})
    available = []
    for key in sorted(_TENDER_MULTI_PROVIDER_LABELS):
        if key not in registered:
            continue
        if key in {"etm_ipro", "lemana_b2b"}:
            provider = providers.get(key) if isinstance(providers, dict) else None
            try:
                if provider is None or provider.configured is not True:
                    continue
            except Exception:
                continue
        if key == "vseinstrumenti":
            try:
                # Credential changes take this lock before rebuilding the
                # runtime. Callers release _sourcing_runtime_lock first to
                # preserve that lock order and avoid an update/capability
                # deadlock.
                with VI_CREDENTIAL_LOCK:
                    vi_settings = app_settings_service.settings.sourcing.vseinstrumenti
                    vi_adapter = getattr(runtime, "execution_providers", {}).get(key)
                    if (not vi_settings.enabled or not is_valid_region_id(vi_settings.region_id)
                            or vi_adapter is None
                            or getattr(vi_adapter, "credential_generation", None) != vi_settings.credential_generation
                            or secret_store.get(VSEINSTRUMENTI_BEARER_TOKEN_CONFIGURED)
                            != vi_settings.credential_generation):
                        continue
            except Exception:
                continue
        if key == "tstn":
            if not TSTN_PUBLIC_LIVE_EXECUTION_ENABLED:
                continue
            preparation = getattr(runtime, "_tstn_runtime", None)
            try:
                readiness = preparation.readiness
                if not readiness.configured or readiness.catalog_state not in {
                    "ready", "integrity_unconfirmed",
                }:
                    continue
            except Exception:
                continue
        # VI's execution registration and the current marker are both
        # required; the token value itself is never read here.
        available.append(key)
    return tuple(available)


def _primary_provider_options(runtime) -> list[dict[str, Any]]:
    available = set(_available_tender_multi_provider_keys(runtime))
    options = []
    for key, label in _TENDER_PRIMARY_PROVIDER_LABELS.items():
        if key in available:
            options.append({"key": key, "label": label, "description": _TENDER_PRIMARY_PROVIDER_DESCRIPTIONS[key], "available": True, "reason": ""})
            continue
        reason = "Поставщик пока не настроен локально."
        if key == "tstn":
            if not TSTN_PUBLIC_LIVE_EXECUTION_ENABLED:
                reason = "Онлайн-поиск ТСТН пока отключён администратором."
            else:
                preparation = getattr(runtime, "_tstn_runtime", None)
                try:
                    readiness = preparation.readiness
                    if not readiness.configured:
                        reason = "Не настроены локальные учётные данные ТСТН."
                    elif readiness.catalog_state not in {"ready", "integrity_unconfirmed"}:
                        reason = "Локальный каталог ТСТН ещё не готов."
                except Exception:
                    reason = "Состояние ТСТН сейчас недоступно."
        options.append({"key": key, "label": label, "description": _TENDER_PRIMARY_PROVIDER_DESCRIPTIONS[key], "available": False, "reason": reason})
    return options


def _public_selection_runner(runtime, provider_keys: tuple[str, ...]) -> ProviderRunner:
    runner = getattr(runtime, "provider_runner", None)
    if runner is None:
        runner = getattr(getattr(runtime, "service", None), "provider_runner", None)
    if runner is None:
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_UNAVAILABLE",
            "message": "Один или несколько поставщиков недоступны.",
        })
    if "tstn" not in provider_keys:
        return runner
    if not TSTN_PUBLIC_LIVE_EXECUTION_ENABLED:
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_UNAVAILABLE",
            "message": "Онлайн-поиск ТЕХНОНИКОЛЬ пока отключён администратором.",
        })
    preparation = getattr(runtime, "_tstn_runtime", None)
    try:
        private_runner = preparation.create_private_provider_runner()
        private_registry = private_runner._registry
        registry = dict(runner._registry)
        registry["tstn"] = private_registry["tstn"]
        return ProviderRunner(registry)
    except Exception:
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_UNAVAILABLE",
            "message": "Локальный каталог ТЕХНОНИКОЛЬ не готов к безопасному поиску.",
        }) from None


def _tstn_private_dedupe_revision(runtime) -> str | None:
    """Opaque request fingerprint; never projected to public or durable data."""
    if not TSTN_PUBLIC_LIVE_EXECUTION_ENABLED:
        return None
    preparation = getattr(runtime, "_tstn_runtime", None)
    try:
        adapter = preparation.adapter
        readiness = preparation.readiness
        if adapter is None or not readiness.configured:
            return None
        return stable_fingerprint({
            "credential_generation": adapter.credential_generation,
            "catalog_revision": adapter._catalog_revision(),
            "adapter_revision": getattr(adapter, "adapter_revision", "m6p-tn4a-outcome-adapter-v1"),
        })
    except Exception:
        return None


def _manual_tender_vi_config_revision(runtime) -> str | None:
    """Return an opaque, current VI configuration revision for private dedupe."""
    try:
        # This reads only the configured marker, never the bearer token. The
        # same lock makes the adapter revision and current settings coherent
        # with credential replacement/runtime rebuild.
        with VI_CREDENTIAL_LOCK:
            vi_settings = app_settings_service.settings.sourcing.vseinstrumenti
            vi_adapter = getattr(runtime, "execution_providers", {}).get("vseinstrumenti")
            if (not vi_settings.enabled or not is_valid_region_id(vi_settings.region_id)
                    or vi_adapter is None
                    or getattr(vi_adapter, "credential_generation", None) != vi_settings.credential_generation
                    or secret_store.get(VSEINSTRUMENTI_BEARER_TOKEN_CONFIGURED)
                    != vi_settings.credential_generation):
                return None
            affinity_factory = getattr(vi_adapter, "_affinity", None)
            affinity = affinity_factory() if callable(affinity_factory) else None
            config_revision = getattr(affinity, "config_revision", None)
            if not isinstance(config_revision, str) or not re.fullmatch(r"[a-f0-9]{64}", config_revision):
                return None
            return stable_fingerprint({
                "adapter_config_revision": config_revision,
                "region_id": str(vi_settings.region_id),
            })
    except Exception:
        return None


@app.get("/api/sourcing/provider-selection-capabilities", dependencies=[Depends(require_authenticated)])
@app.get("/api/manual-tenders/sourcing/multi-provider-capabilities", dependencies=[Depends(require_authenticated)])
def get_multi_provider_sourcing_capabilities(_user: CurrentUser = Depends(require_authenticated)):
    with _sourcing_runtime_lock:
        runtime = sourcing_runtime
    available = set(_available_tender_multi_provider_keys(runtime))
    providers = [
        {"key": key, "label": label}
        for key, label in _TENDER_PRIMARY_PROVIDER_LABELS.items()
        if key in available
    ]
    return {
        "enabled": bool(providers),
        "source_mode": SourcingSourceMode.PROVIDER_ONLY.value,
        "providers": providers,
        "options": _primary_provider_options(runtime),
        "min_providers": _TENDER_MULTI_PROVIDER_MIN,
        "max_providers": len(_TENDER_PRIMARY_PROVIDER_LABELS),
        "max_rows": 100,
        "max_result_limit": 20,
        "export_supported": True,
    }


@app.get("/api/sourcing/providers/tstn/readiness", dependencies=[Depends(require_admin)])
def get_tstn_admin_readiness(_user: CurrentUser = Depends(require_admin)):
    """Return local TN4B readiness facts without reading credential values."""
    with _sourcing_runtime_lock:
        runtime = sourcing_runtime
    preparation = getattr(runtime, "_tstn_runtime", None)
    if preparation is None:
        return {
            "configuration_enabled": False,
            "credentials_configured": False,
            "catalog_present": False,
            "catalog_state": "not_prepared",
            "last_synced_at": None,
            "item_count": 0,
            "search_index_ready": False,
            "live_gate_enabled": TSTN_PUBLIC_LIVE_EXECUTION_ENABLED,
            "live_verified": False,
        }
    readiness = preparation.readiness
    mirror = getattr(preparation, "_mirror", None)
    stats = {}
    if mirror is not None:
        try:
            stats = mirror.stats()
        except Exception:
            stats = {}
    try:
        configuration_enabled = app_settings_service.settings.sourcing.tstn.enabled is True
    except Exception:
        configuration_enabled = False
    return {
        "configuration_enabled": configuration_enabled,
        "credentials_configured": readiness.configured is True,
        "catalog_present": mirror is not None,
        "catalog_state": readiness.catalog_state,
        "last_synced_at": stats.get("last_synced_at") or None,
        "item_count": int(stats.get("item_count") or 0),
        "search_index_ready": stats.get("search_index_ready") is True,
        "live_gate_enabled": TSTN_PUBLIC_LIVE_EXECUTION_ENABLED,
        "live_verified": readiness.live_verified is True,
    }


def _admit_public_provider_selection(
    provider_keys: list[str],
    *,
    legacy_provider: str | None,
    source_mode: SourcingSourceMode,
    runtime=None,
    service=None,
) -> tuple[ProviderSelection, Any, ProviderRunner]:
    if source_mode != SourcingSourceMode.PROVIDER_ONLY or legacy_provider is not None:
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_MODE_UNSUPPORTED",
            "message": "Выбор нескольких источников доступен только для поиска у поставщиков.",
        })
    if not isinstance(provider_keys, list) or not 1 <= len(provider_keys) <= len(_TENDER_PRIMARY_PROVIDER_LABELS):
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_SELECTION_INVALID",
            "message": "Нужно выбрать от одного до трёх разных поставщиков.",
        })
    try:
        selection = ProviderSelection(provider_keys=tuple(provider_keys))
    except Exception:
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_SELECTION_INVALID",
            "message": "Список поставщиков не прошёл проверку.",
        }) from None
    if not set(selection.provider_keys).issubset(_TENDER_PRIMARY_PROVIDER_LABELS):
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_UNAVAILABLE",
            "message": "Один или несколько выбранных поставщиков недоступны.",
        })
    if runtime is None or service is None:
        with _sourcing_runtime_lock:
            runtime = sourcing_runtime
            service = runtime.service
    available = set(_available_tender_multi_provider_keys(runtime))
    if not set(selection.provider_keys).issubset(available):
        options = {item["key"]: item for item in _primary_provider_options(runtime)}
        selected_reason = next((options[key]["reason"] for key in selection.provider_keys
                                if key in options and not options[key]["available"]), "")
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_UNAVAILABLE",
            "message": selected_reason or "Один или несколько выбранных поставщиков недоступны.",
        })
    return selection, service, _public_selection_runner(runtime, selection.provider_keys)


def _submit_manual_tender_multi_provider(
    tender_id: str,
    request: ManualTenderSourcingRequest,
    user: CurrentUser,
) -> dict[str, Any]:
    if request.providers is None:
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_SELECTION_REQUIRED",
            "message": "Выберите от одного до трёх поставщиков.",
        })
    if request.source_mode != SourcingSourceMode.PROVIDER_ONLY:
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_MODE_UNSUPPORTED",
            "message": "Сравнение доступно только для поиска у поставщиков.",
        })
    if request.provider is not None:
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_LEGACY_PROVIDER_FORBIDDEN",
            "message": "Для сравнения используйте список поставщиков.",
        })
    if (len(request.providers) < _TENDER_MULTI_PROVIDER_MIN
            or len(request.providers) > len(_TENDER_PRIMARY_PROVIDER_LABELS)
            or len(set(request.providers)) != len(request.providers)):
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_SELECTION_INVALID",
            "message": "Нужно выбрать от одного до трёх разных поставщиков.",
        })
    if any(key not in _TENDER_MULTI_PROVIDER_LABELS for key in request.providers):
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_UNAVAILABLE",
            "message": "Один или несколько выбранных поставщиков недоступны.",
        })
    if len(request.source_row_ids) > 100:
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_ROW_LIMIT",
            "message": "Для сравнения можно выбрать не более 100 позиций.",
        })
    if request.limit > 20:
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_RESULT_LIMIT",
            "message": "Для сравнения можно запросить не более 20 предложений у поставщика.",
        })

    with _sourcing_runtime_lock:
        runtime = sourcing_runtime
        service = runtime.service
    available = set(_available_tender_multi_provider_keys(runtime))
    if not set(request.providers).issubset(available) or service.provider_runner is None:
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_UNAVAILABLE",
            "message": "Один или несколько выбранных поставщиков недоступны.",
        })
    try:
        selection = ProviderSelection(provider_keys=tuple(request.providers))
    except Exception:
        raise HTTPException(400, detail={
            "code": "MULTI_PROVIDER_SELECTION_INVALID",
            "message": "Нужно выбрать доступных поставщиков.",
        }) from None
    execution_runner = _public_selection_runner(runtime, selection.provider_keys)
    if service.provider_runner is not execution_runner:
        # TSTN remains private in the ordinary runtime. Add only its validated
        # adapter to this explicitly admitted request-local execution copy.
        from copy import copy
        service = copy(service)
        service.provider_runner = execution_runner

    repository = tender_repository
    run_store = tender_sourcing_runs
    owner_id = _tender_owner_key(user)
    try:
        snapshot = capture_multi_provider_tender_snapshot(repository, tender_id, owner_id)
        workspace_path, _ = repository.workspace_path(tender_id, owner_id)
        if workspace_path.resolve() != snapshot.workspace_path.resolve():
            raise TenderWorkspaceError("Данные тендера изменились до начала подбора.", 409, "TENDER_WORKSPACE_CHANGED")
        metadata = repository.verify_sourcing_snapshot(
            workspace_path, tender_id, owner_id,
            source_sha256=snapshot.source_sha256, revision=snapshot.workspace_revision,
        )
        if _tender_sourcing_integrity_fingerprint(metadata) != snapshot.source_fingerprint:
            raise TenderWorkspaceError("Данные тендера изменились до начала подбора.", 409, "TENDER_WORKSPACE_CHANGED")
        source_rows = metadata.get("rows")
        if not isinstance(source_rows, list):
            raise TenderWorkspaceError("Строки тендера повреждены.", 409, "TENDER_WORKSPACE_CORRUPT")
        TenderSourcingRowAdapter.selected_rows(source_rows, list(request.source_row_ids))
    except MultiProviderOrchestrationError:
        raise HTTPException(409, detail={
            "code": MultiProviderOrchestrationCode.SNAPSHOT_CHANGED.value,
            "message": "Данные тендера изменились. Обновите тендер и повторите попытку.",
        }) from None
    except (TenderWorkspaceError, TenderActivityConflict) as exc:
        raise _tender_http_error(exc) from exc

    source_mode = SourcingSourceMode.PROVIDER_ONLY
    selected_ids = tuple(request.source_row_ids)
    dedupe_payload = {
        "kind": "manual_tender_multi_provider_m4a_v1",
        "tender_id": tender_id,
        "source_sha256": snapshot.source_sha256,
        "workspace_revision": snapshot.workspace_revision,
        "source_row_ids": sorted(selected_ids),
        "provider_keys": selection.provider_keys,
        "source_mode": source_mode.value,
        "limit": request.limit,
    }
    if "vseinstrumenti" in selection.provider_keys:
        vi_config_revision = _manual_tender_vi_config_revision(runtime)
        if vi_config_revision is None:
            raise HTTPException(400, detail={
                "code": "MULTI_PROVIDER_UNAVAILABLE",
                "message": "Один или несколько выбранных поставщиков недоступны.",
            })
        # Keep this safe opaque revision solely inside the in-memory job
        # dedupe fingerprint. It is not part of any public or durable model.
        dedupe_payload["provider_config_revisions"] = {
            "vseinstrumenti": vi_config_revision,
        }
    if "tstn" in selection.provider_keys:
        tstn_revision = _tstn_private_dedupe_revision(runtime)
        if tstn_revision is None:
            raise HTTPException(400, detail={
                "code": "MULTI_PROVIDER_UNAVAILABLE",
                "message": "Локальный каталог ТЕХНОНИКОЛЬ не готов к безопасному поиску.",
            })
        dedupe_payload["provider_config_revisions"] = {
            **dedupe_payload.get("provider_config_revisions", {}),
            "tstn": tstn_revision,
        }
    dedupe_key = stable_fingerprint(dedupe_payload)

    def run(progress):
        result = execute_multi_provider_tender_run(
            snapshot=snapshot,
            selection=selection,
            selected_source_row_ids=selected_ids,
            source_mode=source_mode,
            service=service,
            store=run_store,
            limit=request.limit,
            progress=progress,
        )
        summary = project_multi_provider_summary(result.run)
        summary["run_status"] = summary.pop("status")
        summary["positions_total"] = len(selected_ids)
        summary["positions_processed"] = len(result.run.rows)
        summary["failure_code"] = result.failure_code.value if result.failure_code else None
        return summary

    try:
        job = job_service.submit(
            run, lane=SOURCING, kind="manual_tender_multi_provider_m4a",
            owner_id=_job_owner_id(user), dedupe_key=dedupe_key,
        )
    except JobAdmissionError as exc:
        raise _job_admission_http_error(exc) from exc
    return job.public()


@app.post("/api/manual-tenders/{tender_id}/sourcing", status_code=202, dependencies=[Depends(require_authenticated)])
def start_manual_tender_sourcing(
    tender_id: str,
    request: ManualTenderSourcingRequest,
    user: CurrentUser = Depends(require_authenticated),
):
    if "providers" in request.model_fields_set:
        return _submit_manual_tender_multi_provider(tender_id, request, user)
    return _submit_manual_tender_sourcing(tender_id, request, user)


@app.get("/api/manual-tenders/{tender_id}/runs", dependencies=[Depends(require_authenticated)])
def list_manual_tender_runs(tender_id: str, user: CurrentUser = Depends(require_authenticated)):
    lease = None
    try:
        path, metadata, lease = _tender_run_snapshot(tender_id, _tender_owner_key(user))
        return tender_sourcing_runs.list_public_mixed(path, metadata["tender_id"])
    except Exception as exc:
        if isinstance(exc, (TenderWorkspaceError, TenderActivityConflict)):
            raise _tender_http_error(exc) from exc
        raise
    finally:
        if lease is not None:
            lease.release()


@app.get("/api/manual-tenders/{tender_id}/runs/{run_id}", dependencies=[Depends(require_authenticated)])
def get_manual_tender_run(
    tender_id: str,
    run_id: str,
    user: CurrentUser = Depends(require_authenticated),
):
    lease = None
    try:
        path, metadata, lease = _tender_run_snapshot(tender_id, _tender_owner_key(user))
        return tender_sourcing_runs.get_public_mixed(path, metadata["tender_id"], run_id)
    except Exception as exc:
        if isinstance(exc, (TenderWorkspaceError, TenderActivityConflict)):
            raise _tender_http_error(exc) from exc
        raise
    finally:
        if lease is not None:
            lease.release()


@app.get(
    "/api/manual-tenders/{tender_id}/runs/{run_id}/history-decisions",
    dependencies=[Depends(require_authenticated)],
)
def get_manual_tender_history_decisions(
    tender_id: str,
    run_id: str,
    user: CurrentUser = Depends(require_authenticated),
):
    lease = None
    try:
        workspace_path, workspace, lease = tender_repository.acquire_sourcing_workspace(
            tender_id, _tender_owner_key(user),
        )
        run = tender_sourcing_runs.get_public(workspace_path, tender_id, run_id)
        return tender_history_decisions.get_snapshot(workspace_path, workspace, run, tender_id, run_id)
    except Exception as exc:
        if isinstance(exc, (TenderWorkspaceError, TenderActivityConflict)):
            raise _tender_http_error(exc) from exc
        raise
    finally:
        if lease is not None:
            lease.release()


_MANUAL_HISTORY_REASON_MESSAGES = {
    "HISTORY_CANDIDATE_SOURCE_CONFLICT": "Артикул, модель или другие исходные характеристики противоречат записи истории.",
    "HISTORY_CANDIDATE_UNIT_CONFLICT": "Единица измерения несовместима или не подтверждена.",
    "HISTORY_CANDIDATE_PRICE_INVALID": "Для записи нет подтверждённой положительной цены с НДС.",
    "HISTORY_CANDIDATE_PRICE_BASIS_INVALID": "Для записи не подтверждена цена с НДС.",
    "HISTORY_CANDIDATE_CURRENCY_INVALID": "Цена записи не подтверждена в рублях.",
    "HISTORY_CANDIDATE_DATE_INVALID": "Дата или история выбранной закупки не прошла проверку.",
    "HISTORY_CANDIDATE_PROVENANCE_INVALID": "Для записи не подтверждена целостность истории закупки.",
    "HISTORY_CANDIDATE_MATCH_NOT_CONFIRMABLE": "Автоматическая оценка не допускает подтверждение этой записи.",
    "HISTORY_CANDIDATE_EVIDENCE_INVALID": "Данных этой записи недостаточно для подтверждения.",
}


@app.post(
    "/api/manual-tenders/{tender_id}/runs/{run_id}/history-search",
    dependencies=[Depends(require_authenticated)],
)
def search_manual_tender_history(
    tender_id: str,
    run_id: str,
    request: ManualTenderHistorySearchRequest,
    user: CurrentUser = Depends(require_authenticated),
):
    workspace_lease = history_lease = None
    try:
        workspace_path, workspace, workspace_lease = tender_repository.acquire_sourcing_workspace(
            tender_id, _tender_owner_key(user),
        )
        run = tender_sourcing_runs.get_public(workspace_path, tender_id, run_id)
        try:
            history_lease = one_c_history_activity.acquire_sourcing()
        except OneCHistoryActivityConflict as exc:
            raise _one_c_history_http_error(exc) from exc
        active_version = one_c_history_repository.catalog_version()
        if not active_version or active_version != run.get("history_catalog_version"):
            raise TenderWorkspaceError(
                "История 1С была обновлена после этого подбора. Запустите подбор заново, чтобы искать и подтверждать записи в актуальной версии истории.",
                409,
                "TENDER_HISTORY_SNAPSHOT_CHANGED",
            )
        source, canonical, decision_revision = tender_history_decisions.manual_search_context(
            workspace_path, workspace, run, tender_id, run_id, request.source_row_id,
        )
        route = canonical.get("route") if isinstance(canonical.get("route"), dict) else {}
        if route.get("history_catalog_version") != active_version:
            raise TenderWorkspaceError(
                "История 1С была обновлена после этого подбора. Запустите подбор заново, чтобы искать и подтверждать записи в актуальной версии истории.",
                409,
                "TENDER_HISTORY_SNAPSHOT_CHANGED",
            )
        provider = sourcing_runtime.one_c_history_provider
        if provider is None:
            raise TenderWorkspaceError("История 1С недоступна.", 503, "ONE_C_HISTORY_UNAVAILABLE")
        intent = build_fallback_intent(TenderSourcingRowAdapter.convert(source))
        found = provider.manual_search(intent, request.query, limit=request.limit)
        results = []
        for result in found:
            candidate = manual_search_candidate(result["offer"], result["match"], str(result["variant_id"]))
            detail = tender_history_decisions.manual_candidate_detail(
                workspace_path, workspace, run, tender_id, run_id,
                request.source_row_id, candidate,
            )
            offer = detail["offer"]
            provenance = detail["price_provenance"]
            reason = detail.get("reason_code")
            warehouse, warehouse_truncated = bounded_utf8_text(provenance.get("warehouse"), 128)
            counterparty, counterparty_truncated = bounded_utf8_text(provenance.get("counterparty"), 120)
            results.append({
                "history_item_id": offer.get("source_item_id", ""),
                "variant_id": detail.get("manual_variant_id", ""),
                "title": offer.get("title", ""),
                "article": offer.get("article", ""),
                "manufacturer": offer.get("manufacturer", ""),
                "characteristic": offer.get("history_characteristic", ""),
                "price": offer.get("price"),
                "currency": offer.get("currency", ""),
                "currency_code": provenance.get("currency_code") or offer.get("currency", ""),
                "currency_status": provenance.get("currency_status"),
                "currency_basis": provenance.get("currency_basis"),
                "currency_default_applied": provenance.get("currency_default_applied") is True,
                "price_unit": offer.get("price_unit", ""),
                "purchase_date": provenance.get("purchase_date"),
                "counterparty": " ".join(counterparty.split()),
                "counterparty_truncated": counterparty_truncated or provenance.get("counterparty_truncated") is True,
                "warehouse": " ".join(warehouse.split()),
                "warehouse_truncated": warehouse_truncated or provenance.get("warehouse_truncated") is True,
                "selected_event_id": provenance.get("selected_event_id"),
                "snapshot_version": provenance.get("snapshot_version"),
                "match_decision": detail["match"].get("decision"),
                "confirmable_for_manual_search": detail["confirmable_for_manual_search"],
                "commercial_usable": detail.get("commercial_usable"),
                "effective_price": provenance.get("effective_unit_price_gross"),
                "price_suppressed": provenance.get("offer_price_suppressed") is True,
                "reason_code": reason,
                "commercial_reason_code": detail.get("reason_code_commercial"),
                "reason": _MANUAL_HISTORY_REASON_MESSAGES.get(reason, "Запись требует дополнительной проверки.") if reason else "",
                "unit_compatible": bool(result.get("unit_compatible")),
            })
        return {
            "tender_id": tender_id,
            "run_id": run_id,
            "source_row_id": request.source_row_id,
            "decision_revision": decision_revision,
            "snapshot_version": active_version,
            "results": results[:20],
        }
    except Exception as exc:
        if isinstance(exc, TenderWorkspaceError):
            raise _tender_http_error(exc) from exc
        if isinstance(exc, TenderActivityConflict):
            raise _tender_http_error(exc) from exc
        raise
    finally:
        if history_lease is not None:
            history_lease.release()
        if workspace_lease is not None:
            workspace_lease.release()


@app.post(
    "/api/manual-tenders/{tender_id}/runs/{run_id}/history-decisions",
    dependencies=[Depends(require_authenticated)],
)
def confirm_manual_tender_history_candidate(
    tender_id: str,
    run_id: str,
    request: ManualTenderHistoryConfirmationRequest,
    user: CurrentUser = Depends(require_authenticated),
):
    lease = history_lease = None
    try:
        workspace_path, workspace, lease = tender_repository.acquire_sourcing_workspace(
            tender_id, _tender_owner_key(user),
        )
        run = tender_sourcing_runs.get_public(workspace_path, tender_id, run_id)
        if request.confirmation_mode == "EXPLICIT_MANUAL_HISTORY_SEARCH":
            try:
                history_lease = one_c_history_activity.acquire_sourcing()
            except OneCHistoryActivityConflict as exc:
                raise _one_c_history_http_error(exc) from exc
            active_version = one_c_history_repository.catalog_version()
            if not active_version or active_version != run.get("history_catalog_version"):
                raise TenderWorkspaceError(
                    "История 1С была обновлена после этого подбора. Запустите подбор заново, чтобы искать и подтверждать записи в актуальной версии истории.",
                    409,
                    "TENDER_HISTORY_SNAPSHOT_CHANGED",
                )
            source, _canonical, _revision = tender_history_decisions.manual_search_context(
                workspace_path, workspace, run, tender_id, run_id, request.source_row_id,
            )
            provider = sourcing_runtime.one_c_history_provider
            reference = request.manual_history_ref
            materialization_source = source
            if request.source_unit_override:
                materialization_source = {
                    **source,
                    "raw_unit": request.source_unit_override.strip(),
                    "unit_basis": parse_unit_basis(request.source_unit_override),
                }
            if reference is not None and reference.variant_id:
                materialized = provider.materialize_manual_ref(
                    build_fallback_intent(TenderSourcingRowAdapter.convert(materialization_source)),
                    history_item_id=reference.history_item_id,
                    variant_id=reference.variant_id,
                ) if provider is not None else None
            elif reference is not None and reference.title:
                materialized = provider.materialize_displayed_history(
                    build_fallback_intent(TenderSourcingRowAdapter.convert(materialization_source)),
                    history_item_id=reference.history_item_id,
                    title=reference.title,
                    article=reference.article,
                    manufacturer=reference.manufacturer,
                    characteristic=reference.characteristic,
                ) if provider is not None else None
            else:
                materialized = None
            if materialized is None:
                raise TenderWorkspaceError("Выбранная запись больше не найдена в закреплённой истории 1С.", 409, "TENDER_HISTORY_CANDIDATE_NOT_FOUND")
            candidate = manual_search_candidate(
                materialized["offer"], materialized["match"], str(materialized["variant_id"]),
            )
            return tender_history_decisions.confirm_manual_search(
                workspace_path, workspace, run,
                tender_id=tender_id, run_id=run_id,
                source_row_id=request.source_row_id,
                expected_revision=request.expected_revision,
                candidate=candidate,
                actor_username=user.username,
                actor_role=user.role.value,
                source_unit_override=request.source_unit_override,
            )
        return tender_history_decisions.confirm(
            workspace_path, workspace, run,
            tender_id=tender_id, run_id=run_id,
            source_row_id=request.source_row_id,
            candidate_offer_id=request.candidate_offer_id or "",
            expected_revision=request.expected_revision,
            confirmation_mode=request.confirmation_mode,
            explicit_identity_assertion=request.explicit_identity_assertion,
            actor_username=user.username, actor_role=user.role.value,
        )
    except Exception as exc:
        if isinstance(exc, (TenderWorkspaceError, TenderActivityConflict)):
            raise _tender_http_error(exc) from exc
        raise
    finally:
        if history_lease is not None:
            history_lease.release()
        if lease is not None:
            lease.release()


@app.post(
    "/api/manual-tenders/{tender_id}/runs/{run_id}/history-decisions/{decision_id}/revoke",
    dependencies=[Depends(require_authenticated)],
)
def revoke_manual_tender_history_confirmation(
    tender_id: str,
    run_id: str,
    decision_id: str,
    request: ManualTenderHistoryRevocationRequest,
    user: CurrentUser = Depends(require_authenticated),
):
    lease = None
    try:
        workspace_path, workspace, lease = tender_repository.acquire_sourcing_workspace(
            tender_id, _tender_owner_key(user),
        )
        run = tender_sourcing_runs.get_public(workspace_path, tender_id, run_id)
        return tender_history_decisions.revoke(
            workspace_path, workspace, run,
            tender_id=tender_id, run_id=run_id, decision_id=decision_id,
            expected_revision=request.expected_revision,
            actor_username=user.username, actor_role=user.role.value,
        )
    except Exception as exc:
        if isinstance(exc, (TenderWorkspaceError, TenderActivityConflict)):
            raise _tender_http_error(exc) from exc
        raise
    finally:
        if lease is not None:
            lease.release()


def _price_export_confirmation_error(code: str, message: str, summary: dict[str, Any]) -> HTTPException:
    return HTTPException(409, detail={"code": code, "message": message, "summary": summary})


def _resolve_manual_tender_export_run(
    workspace_path,
    workspace: dict[str, Any],
    tender_id: str,
    run_id: str,
    *,
    include_historical_prices: bool,
):
    internal = tender_sourcing_runs.get_internal_mixed(workspace_path, tender_id, run_id)
    if isinstance(internal, dict):
        run = tender_sourcing_runs.get_public(workspace_path, tender_id, run_id)
        snapshot = tender_history_decisions.get_snapshot(workspace_path, workspace, run, tender_id, run_id)
        decisions = tender_price_resolver.resolve_run(
            workspace, run, tender_id=tender_id, run_id=run_id,
            include_historical_prices=include_historical_prices,
            human_history_decisions=snapshot["effective"],
        )
        return run, snapshot, decisions

    # V2 is immutable provider evidence without history decisions. It is mapped
    # through the same price/unit/provenance resolver as the established export.
    run = tender_sourcing_runs.get_public_mixed(workspace_path, tender_id, run_id)
    snapshot = {"effective": {}, "decision_revision": 0, "decision_digest": ""}
    decisions = tender_price_resolver.resolve_multi_provider_run(
        workspace, internal, tender_id=tender_id, run_id=run_id,
    )
    return run, snapshot, decisions


def _submit_manual_tender_price_export(
    tender_id: str,
    run_id: str,
    request: ManualTenderPriceExportRequest,
    user: CurrentUser,
) -> dict[str, Any]:
    lease = None
    owner_id = _tender_owner_key(user)
    try:
        workspace_path, workspace, lease = tender_repository.acquire_sourcing_workspace(tender_id, owner_id)
        # Resolve history once with consent to identify whether explicit consent
        # is needed, then resolve using only the submitted policy options.
        run, decision_snapshot, with_history = _resolve_manual_tender_export_run(
            workspace_path, workspace, tender_id, run_id, include_historical_prices=True,
        )
        history_summary = summarize_decisions(with_history)
        if (
            history_summary["historical_count"]
            and not request.include_historical_prices
            and not request.historical_decision_confirmed
        ):
            raise _price_export_confirmation_error(
                "TENDER_EXPORT_HISTORICAL_CONFIRMATION_REQUIRED",
                "В выбранном запуске есть исторические цены 1С. Выберите, включать их или продолжить без них.",
                history_summary,
            )
        decisions = _resolve_manual_tender_export_run(
            workspace_path, workspace, tender_id, run_id,
            include_historical_prices=request.include_historical_prices,
        )[2]
        summary = summarize_decisions(decisions)
        if summary["priced_count"] == 0:
            raise _price_export_confirmation_error(
                "TENDER_EXPORT_NO_ELIGIBLE_PRICES",
                "В выбранном запуске нет безопасных цен для экспорта.",
                summary,
            )
        if summary["blank_count"] and not request.allow_partial:
            raise _price_export_confirmation_error(
                "TENDER_EXPORT_PARTIAL_CONFIRMATION_REQUIRED",
                "Часть выбранных строк останется без цены. Подтвердите частичный экспорт.",
                summary,
            )

        source_sha = str(workspace["source_sha256"])
        revision = int(workspace["revision"])
        owner_job_id = _job_owner_id(user)

        def run_export(progress):
            progress(0, 1, "Повторно проверяем запуск и книгу")
            current_workspace = tender_repository.verify_sourcing_snapshot(
                workspace_path, tender_id, owner_id,
                source_sha256=source_sha, revision=revision,
            )
            current_run, current_history_decisions, current_decisions = _resolve_manual_tender_export_run(
                workspace_path, current_workspace, tender_id, run_id,
                include_historical_prices=request.include_historical_prices,
            )
            if (
                current_history_decisions["decision_revision"] != decision_snapshot["decision_revision"]
                or current_history_decisions["decision_digest"] != decision_snapshot["decision_digest"]
            ):
                raise TenderWorkspaceError(
                    "Подтверждения истории изменились после проверки экспорта. Повторите экспорт.",
                    409, "TENDER_HISTORY_DECISIONS_CHANGED",
                )
            current_summary = summarize_decisions(current_decisions)
            if current_summary["priced_count"] == 0 or (
                current_summary["blank_count"] and not request.allow_partial
            ):
                raise TenderWorkspaceError(
                    "Условия безопасного экспорта изменились. Повторите проверку.",
                    409, "TENDER_EXPORT_POLICY_CHANGED",
                )
            progress(0, 1, "Формируем копию исходной книги")
            artifact = tender_price_exports.create_completed(
                workspace_path, current_workspace, current_run, current_decisions,
                owner_id=owner_id, allow_partial=request.allow_partial,
                include_historical_prices=request.include_historical_prices,
                history_decision_revision=current_history_decisions["decision_revision"],
                history_decision_digest=current_history_decisions["decision_digest"],
                builder=tender_xlsx_price_exporter,
            )
            progress(1, 1, "Экспорт готов")
            return artifact

        dedupe_key = stable_fingerprint({
            "kind": "manual_tender_price_export",
            "tender_id": tender_id,
            "run_id": run_id,
            "source_sha256": source_sha,
            "workspace_revision": revision,
            "policy_revision": "xlsx-price-export-v1",
            "history_decision_revision": decision_snapshot["decision_revision"],
            "history_decision_digest": decision_snapshot["decision_digest"],
            "allow_partial": request.allow_partial,
            "include_historical_prices": request.include_historical_prices,
        })
        try:
            job = job_service.submit(
                run_export,
                lane=DOCUMENT_PROCESSING,
                kind="manual_tender_price_export",
                owner_id=owner_job_id,
                dedupe_key=dedupe_key,
                release_callbacks=[lease.release],
            )
            lease = None  # JobService now owns release, including dedupe/admission.
            return job.public()
        except JobAdmissionError as exc:
            raise _job_admission_http_error(exc) from exc
    except Exception as exc:
        if lease is not None:
            lease.release()
        if isinstance(exc, HTTPException):
            raise
        if isinstance(exc, (TenderWorkspaceError, TenderActivityConflict)):
            raise _tender_http_error(exc) from exc
        raise


@app.post(
    "/api/manual-tenders/{tender_id}/runs/{run_id}/export",
    status_code=202,
    dependencies=[Depends(require_authenticated)],
)
def start_manual_tender_price_export(
    tender_id: str,
    run_id: str,
    request: ManualTenderPriceExportRequest,
    user: CurrentUser = Depends(require_authenticated),
):
    return _submit_manual_tender_price_export(tender_id, run_id, request, user)


@app.get(
    "/api/manual-tenders/{tender_id}/exports",
    dependencies=[Depends(require_authenticated)],
)
def list_manual_tender_price_exports(
    tender_id: str,
    user: CurrentUser = Depends(require_authenticated),
):
    lease = None
    try:
        workspace_path, _workspace, lease = tender_repository.acquire_sourcing_workspace(
            tender_id, _tender_owner_key(user),
        )
        return tender_price_exports.list_public(workspace_path, tender_id, _tender_owner_key(user))
    except Exception as exc:
        if isinstance(exc, (TenderWorkspaceError, TenderActivityConflict)):
            raise _tender_http_error(exc) from exc
        raise
    finally:
        if lease is not None:
            lease.release()


@app.get(
    "/api/manual-tenders/{tender_id}/exports/{export_id}",
    dependencies=[Depends(require_authenticated)],
)
def get_manual_tender_price_export(
    tender_id: str,
    export_id: str,
    user: CurrentUser = Depends(require_authenticated),
):
    lease = None
    try:
        workspace_path, _workspace, lease = tender_repository.acquire_sourcing_workspace(
            tender_id, _tender_owner_key(user),
        )
        return tender_price_exports.get_public(
            workspace_path, tender_id, export_id, _tender_owner_key(user),
        )
    except Exception as exc:
        if isinstance(exc, (TenderWorkspaceError, TenderActivityConflict)):
            raise _tender_http_error(exc) from exc
        raise
    finally:
        if lease is not None:
            lease.release()


@app.get(
    "/api/manual-tenders/{tender_id}/exports/{export_id}/download",
    dependencies=[Depends(require_authenticated)],
)
def download_manual_tender_price_export(
    tender_id: str,
    export_id: str,
    user: CurrentUser = Depends(require_authenticated),
):
    tender_lease = export_lease = None
    try:
        workspace_path, _workspace, tender_lease = tender_repository.acquire_sourcing_workspace(
            tender_id, _tender_owner_key(user),
        )
        path, record, export_lease = tender_price_exports.acquire_download(
            workspace_path, tender_id, export_id, _tender_owner_key(user),
        )

        def release_downloads() -> None:
            if export_lease is not None:
                export_lease()
            if tender_lease is not None:
                tender_lease.release()

        return FileResponse(
            path,
            media_type=XLSX_MIME,
            filename=str(record["filename"]),
            background=BackgroundTask(release_downloads),
        )
    except Exception as exc:
        if export_lease is not None:
            export_lease()
        if tender_lease is not None:
            tender_lease.release()
        if isinstance(exc, (TenderWorkspaceError, TenderActivityConflict)):
            raise _tender_http_error(exc) from exc
        raise


def _sourcing_payload(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "__dataclass_fields__"):
        from dataclasses import asdict

        return asdict(value)
    return value


def _submit_sourcing_maintenance(
    run,
    *,
    owner_id: str,
    kind: str,
    provider_key: str,
):
    try:
        return job_service.submit(
            run,
            lane=SOURCING,
            kind=kind,
            owner_id=owner_id,
            dedupe_key=stable_fingerprint({"kind": kind, "provider": provider_key}),
            fail_if_lane_occupied=True,
        )
    except JobAdmissionError as exc:
        raise _job_admission_http_error(exc) from exc


@app.get("/api/sourcing/providers", dependencies=[Depends(require_authenticated)])
def sourcing_providers():
    return sourcing_service.public_config()


@app.get("/api/sourcing/history-status", dependencies=[Depends(require_authenticated)])
def sourcing_history_status():
    status = dict(one_c_history_repository.sourcing_status())
    status["activity"] = one_c_history_activity.status()
    return status


@app.post("/api/sourcing/providers/lemana_b2b/sync")
def sync_lemana_b2b(admin: CurrentUser = Depends(require_admin)):
    service = sourcing_service
    provider = service.provider("lemana_b2b")
    sync_method = getattr(provider, "sync", None)
    if not callable(sync_method):
        raise HTTPException(404, "Синхронизация Lemana PRO B2B недоступна")

    def run(progress):
        result = sync_method()
        if hasattr(result, "__dataclass_fields__"):
            from dataclasses import asdict

            return asdict(result)
        return _sourcing_payload(result)

    return _submit_sourcing_maintenance(
        run,
        owner_id=_job_owner_id(admin),
        kind="provider_maintenance:lemana_b2b:sync",
        provider_key="lemana_b2b",
    ).public()


@app.get("/api/sourcing/providers/etm_ipro/health", dependencies=[Depends(require_admin)])
def etm_ipro_health():
    provider = sourcing_service.provider("etm_ipro")
    health_method = getattr(provider, "health", None)
    if not callable(health_method):
        raise HTTPException(404, "Проверка ЭТМ iPRO недоступна")
    return _sourcing_payload(health_method())


@app.post("/api/sourcing/providers/etm_ipro/manufacturers/sync")
def sync_etm_ipro_manufacturers(admin: CurrentUser = Depends(require_admin)):
    provider = sourcing_service.provider("etm_ipro")
    method = getattr(provider, "sync_manufacturers", None)
    if not callable(method):
        raise HTTPException(404, "Синхронизация производителей ЭТМ iPRO недоступна")
    return _submit_sourcing_maintenance(
        lambda progress: {"count": method()},
        owner_id=_job_owner_id(admin),
        kind="provider_maintenance:etm_ipro:manufacturers_sync",
        provider_key="etm_ipro",
    ).public()


@app.get("/api/sourcing/providers/etm_ipro/manufacturers/status", dependencies=[Depends(require_authenticated)])
def etm_ipro_manufacturer_status():
    provider = sourcing_service.provider("etm_ipro")
    method = getattr(provider, "manufacturer_status", None)
    if not callable(method):
        raise HTTPException(404, "Статус производителей ЭТМ iPRO недоступен")
    return _sourcing_payload(method())


@app.post("/api/sourcing/providers/etm_ipro/catalog/sync")
def start_etm_ipro_catalog_sync(admin: CurrentUser = Depends(require_admin)):
    provider = sourcing_service.provider("etm_ipro")
    method = getattr(provider, "start_catalog_sync", None)
    if not callable(method):
        raise HTTPException(404, "Синхронизация каталога ЭТМ iPRO недоступна")
    return _submit_sourcing_maintenance(
        lambda progress: _sourcing_payload(method()),
        owner_id=_job_owner_id(admin),
        kind="provider_maintenance:etm_ipro:catalog_sync",
        provider_key="etm_ipro",
    ).public()


@app.get("/api/sourcing/providers/etm_ipro/catalog/status", dependencies=[Depends(require_admin)])
def etm_ipro_catalog_status():
    provider = sourcing_service.provider("etm_ipro")
    method = getattr(provider, "catalog_sync_status", None)
    if not callable(method):
        raise HTTPException(404, "Статус каталога ЭТМ iPRO недоступен")
    payload = _sourcing_payload(method())
    if isinstance(payload, dict):
        payload["snapshot_ready"] = bool(payload.get("url"))
        payload.pop("url", None)
    return payload


@app.post("/api/sourcing/providers/etm_ipro/catalog/import")
def import_etm_ipro_catalog(admin: CurrentUser = Depends(require_admin)):
    provider = sourcing_service.provider("etm_ipro")
    method = getattr(provider, "import_completed_catalog", None)
    if not callable(method):
        raise HTTPException(404, "Импорт каталога ЭТМ iPRO недоступен")
    return _submit_sourcing_maintenance(
        lambda progress: _sourcing_payload(method(progress)),
        owner_id=_job_owner_id(admin),
        kind="provider_maintenance:etm_ipro:catalog_import",
        provider_key="etm_ipro",
    ).public()


@app.post("/api/sourcing/providers/etm_ipro/catalog/reindex")
def reindex_etm_ipro_catalog(admin: CurrentUser = Depends(require_admin)):
    provider = sourcing_service.provider("etm_ipro")
    method = getattr(provider, "rebuild_search_index", None)
    if not callable(method):
        raise HTTPException(404, "Переиндексация каталога ЭТМ iPRO недоступна")
    return _submit_sourcing_maintenance(
        lambda progress: _sourcing_payload(method(progress)),
        owner_id=_job_owner_id(admin),
        kind="provider_maintenance:etm_ipro:catalog_reindex",
        provider_key="etm_ipro",
    ).public()


@app.get("/api/sourcing/catalog/stats", dependencies=[Depends(require_authenticated)])
def sourcing_catalog_stats():
    return sourcing_repository.stats()


@app.get("/api/admin/openapi.json", dependencies=[Depends(require_admin)])
def admin_openapi():
    return get_openapi(title=APP_NAME, version=APP_VERSION, routes=app.routes)


@app.get("/api/admin/docs", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def admin_docs():
    return get_swagger_ui_html(
        openapi_url="/api/admin/openapi.json",
        title=f"{APP_NAME} API docs",
    )


@app.get("/api/admin/redoc", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def admin_redoc():
    return get_redoc_html(
        openapi_url="/api/admin/openapi.json",
        title=f"{APP_NAME} API reference",
    )


@app.get("/demo-catalog", response_class=HTMLResponse, dependencies=[Depends(require_authenticated)])
def demo_catalog(request: Request):
    offers = sourcing_repository.list_by_source(DEMO_CATALOG_SOURCE, limit=500)
    return templates.TemplateResponse(
        request=request,
        name="demo_catalog.html",
        context={"offers": offers, "notice": DEMO_CATALOG_NOTICE},
    )


@app.get("/demo-catalog/products/{offer_id}", response_class=HTMLResponse, dependencies=[Depends(require_authenticated)])
def demo_catalog_product(request: Request, offer_id: str):
    offer = sourcing_repository.get_by_id(offer_id)
    if offer is None or offer.data_provenance.get("source") != DEMO_CATALOG_SOURCE:
        raise HTTPException(404, "Демонстрационное предложение не найдено")
    return templates.TemplateResponse(
        request=request,
        name="demo_product.html",
        context={"offer": offer, "notice": DEMO_CATALOG_NOTICE},
    )


@app.post("/api/sourcing/understand", dependencies=[Depends(require_authenticated)])
def sourcing_understand(request: SourcingRowRequest):
    understanding = sourcing_service.understand_row_result(request.row)
    return {
        "intent": _sourcing_payload(understanding.resolved_intent),
        "understanding": _sourcing_payload(understanding),
        "warnings": list(understanding.warnings),
        "notices": [_sourcing_payload(notice) for notice in understanding.notices],
    }


@app.post("/api/sourcing/search", dependencies=[Depends(require_authenticated)])
def sourcing_search(request: SourcingRowRequest):
    lease = None
    try:
        if getattr(request, "providers", None) is not None:
            selection, service, runner = _admit_public_provider_selection(
                request.providers,
                legacy_provider=request.provider,
                source_mode=request.source_mode,
            )
            understanding = service.understand_row_result(request.row)
            result = service.search_intent_provider_selection(
                understanding.resolved_intent,
                selection=selection,
                limit=max(1, min(request.limit, 20)),
                execution_scope=ProviderExecutionScope(execution_scope_id=uuid4().hex),
                provider_runner=runner,
                understanding=understanding,
            )
            return _sourcing_payload(result)
        if request.source_mode != SourcingSourceMode.PROVIDER_ONLY:
            lease = one_c_history_activity.acquire_sourcing()
        result = sourcing_service.search_row_routed(
            request.row,
            source_mode=request.source_mode,
            provider_key=request.provider,
            limit=max(1, min(request.limit, 100)),
        )
        return _sourcing_payload(result)
    except OneCHistoryActivityConflict as exc:
        raise _one_c_history_http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        if lease is not None:
            lease.release()


class InternetSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0)


class InternetSelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    card_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    card_version: str = Field(pattern=r"^[a-f0-9]{64}$")
    variant_id: str = Field(min_length=1, max_length=2048)


def _require_internet_search() -> InternetSearchLite:
    runtime = _internet_search_runtime()
    if runtime is None:
        raise HTTPException(404, "Интернет-поиск недоступен.")
    return runtime


def _internet_source_row(document_id: str, row_id: str, user: CurrentUser) -> tuple[Path, dict, int]:
    try:
        workspace = workspace_service.get(document_id)
    except FileNotFoundError:
        raise HTTPException(404, "Документ не найден") from None
    metadata = workspace_service.read_json(workspace.metadata_path, default={})
    owner = metadata.get("uploaded_by_user_id")
    if owner and owner != _job_owner_id(user) and user.role is not Role.ADMIN:
        raise HTTPException(404, "Документ не найден")
    result = workspace_service.read_json(workspace.result_path, default={})
    rows = result.get("rows", []) if isinstance(result, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise HTTPException(409, "Сохранённые позиции повреждены.")
    rows = [row for row in rows if str(row.get("id")) == row_id]
    if len(rows) != 1 or rows[0].get("row_type") not in {"item", "component"}:
        raise HTTPException(404, "Позиция не найдена")
    return workspace.root, rows[0], _result_revision(result)


_INTERNET_ROW_PATH = "/api/documents/{document_id}/sourcing/internet/{row_id}"


@app.post(_INTERNET_ROW_PATH, status_code=202, dependencies=[Depends(require_document_activity)])
def start_internet_search(
    document_id: str, row_id: str, request: InternetSearchRequest,
    user: CurrentUser = Depends(require_authenticated),
):
    runtime = _require_internet_search()
    owner = _job_owner_id(user)
    with document_mutation_locks.for_document(document_id):
        workspace_root, row, revision = _internet_source_row(document_id, row_id, user)
        if request.expected_revision != revision:
            raise HTTPException(409, "Позиция изменена. Обновите результаты документа.")
        name = row.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 400 or len(name.split()) > 40:
            raise HTTPException(422, "Для интернет-поиска нужно сохранённое наименование до 400 символов и 40 слов.")
        return runtime.start(
            runtime.folder(owner, workspace_root, row_id), row, revision, owner, sourcing_service,
            lambda run, **options: _submit_document_job(document_id, run, **options),
            lambda: _internet_search_runtime() is runtime,
        )


@app.get(_INTERNET_ROW_PATH, dependencies=[Depends(require_document_activity)])
@app.get(_INTERNET_ROW_PATH + "/{run_id}", dependencies=[Depends(require_document_activity)])
def get_internet_search(
    document_id: str, row_id: str, run_id: str | None = None,
    user: CurrentUser = Depends(require_authenticated),
):
    runtime = _require_internet_search()
    with document_mutation_locks.for_document(document_id):
        workspace_root, row, revision = _internet_source_row(document_id, row_id, user)
        folder = runtime.folder(_job_owner_id(user), workspace_root, row_id)
        try:
            run = runtime.read(folder, run_id) if run_id is not None else runtime.latest(folder)
        except FileNotFoundError:
            raise HTTPException(404, "Запуск интернет-поиска не найден.") from None
        return {
            "run": run,
            "current": bool(run and run.revision == revision and run.row_fingerprint == stable_fingerprint(row)),
        }


@app.put(_INTERNET_ROW_PATH + "/{run_id}/selection", dependencies=[Depends(require_document_activity)])
def select_internet_offer(
    document_id: str, row_id: str, run_id: str, request: InternetSelectionRequest,
    user: CurrentUser = Depends(require_authenticated),
):
    runtime = _require_internet_search()
    with document_mutation_locks.for_document(document_id):
        workspace_root, row, revision = _internet_source_row(document_id, row_id, user)
        try:
            run = runtime.select(
                runtime.folder(_job_owner_id(user), workspace_root, row_id),
                run_id, request.card_id, request.variant_id, request.card_version, row, revision,
            )
        except (FileNotFoundError, UnknownWebCard):
            raise HTTPException(404, "Предложение не найдено в этом запуске.") from None
        except StaleWebRun:
            raise HTTPException(409, "Изменилась позиция или версия предложения. Обновите результаты поиска.") from None
        return {"run": run, "current": True}


@app.post("/api/sourcing/search-intent", dependencies=[Depends(require_authenticated)])
def sourcing_search_intent(request: SourcingIntentRequest):
    if request.source_mode != SourcingSourceMode.PROVIDER_ONLY:
        raise HTTPException(
            400,
            "Поиск по истории требует исходную строку; используйте /api/sourcing/search.",
        )
    try:
        result = sourcing_service.search_intent(
            request.intent,
            provider_key=request.provider,
            limit=max(1, min(request.limit, 100)),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _sourcing_payload(result)


def _submit_sourcing_project_job(
    rows: list[dict[str, Any]],
    *,
    provider_key: str | None,
    limit: int,
    source_mode: SourcingSourceMode = SourcingSourceMode.PROVIDER_ONLY,
    provider_keys: tuple[str, ...] | None = None,
    document_id: str | None = None,
    owner_id: str = "__internal__",
):
    source_mode = SourcingSourceMode(source_mode)
    # Keep the accepted job on the runtime that existed at admission. A later
    # settings refresh may replace the module globals while this job is queued.
    with _sourcing_runtime_lock:
        runtime = sourcing_runtime
        service = (
            sourcing_service
            if sourcing_service is not runtime.service
            else runtime.service
        )
    selection = None
    execution_runner = None
    if provider_keys is not None:
        selection, service, execution_runner = _admit_public_provider_selection(
            list(provider_keys),
            legacy_provider=provider_key,
            source_mode=source_mode,
            runtime=runtime,
            service=service,
        )
        provider = None
    else:
        provider = (
            service.provider(provider_key)
            if source_mode == SourcingSourceMode.PROVIDER_ONLY
            else None
        )
    history = None
    run_id = None
    created_at = datetime.now(timezone.utc).isoformat()
    document_revision = 0
    if document_id is not None:
        workspace = workspace_service.get(document_id)
        document_revision = _result_revision(
            workspace_service.read_json(workspace.result_path, default={})
        )
        history = SourcingRunHistory(workspace.sourcing_runs_dir)
        run_id = history.new_run_id()
    eligible_total = sum(
        1 for row in rows
        if row.get("selected", True) is not False
        and row.get("row_type") in {"item", "component", "item_candidate"}
    )
    progress_state = {"current": 0, "total": eligible_total}
    history_lease = None

    def run(progress):
        telemetry: list[dict[str, Any]] = []
        catalog_version = "unknown"
        captured_history_version: str | None = None

        def tracked_progress(current: int, total: int, message: str) -> None:
            progress_state["current"] = current
            progress_state["total"] = total
            progress(current, total, message)

        try:
            if source_mode == SourcingSourceMode.PROVIDER_ONLY:
                result = service.search_project(
                    rows,
                    provider_key=provider_key,
                    limit=limit,
                    progress=tracked_progress,
                    telemetry=telemetry.append,
                    ai_rerank=False,
                    provider_selection=selection,
                    provider_runner=execution_runner,
                )
                catalog_version = result.catalog_version or "unknown"
            else:
                captured_history_version = one_c_history_repository.catalog_version()
                catalog_version = captured_history_version or "unknown"
                result = service.search_project_routed(
                    rows,
                    source_mode=source_mode,
                    provider_key=provider_key,
                    limit=limit,
                    progress=tracked_progress,
                    telemetry=telemetry.append,
                    ai_rerank=False,
                )
                _assert_project_history_version(result, captured_history_version)
                catalog_version = result.catalog_version or catalog_version
            payload = _sourcing_payload(result)
            if history is not None and run_id is not None:
                completed_at = datetime.now(timezone.utc).isoformat()
                history.write_completed(
                    run_id=run_id,
                    document_id=document_id or "",
                    created_at=created_at,
                    completed_at=completed_at,
                    provider_key=payload.get("provider_key") or (provider.key if provider is not None else ""),
                    provider_label=payload.get("provider_label") or (provider.label if provider is not None else ""),
                    catalog_version=payload.get("catalog_version") or catalog_version,
                    source_mode=source_mode.value,
                    result=result,
                    row_telemetry=telemetry,
                )
                payload["run_id"] = run_id
                payload["run_created_at"] = created_at
                payload["run_completed_at"] = completed_at
            return payload
        except Exception as exc:
            if history is not None and run_id is not None:
                history.write_failed(
                    run_id=run_id,
                    document_id=document_id or "",
                    created_at=created_at,
                    provider_key=provider.key if provider is not None else "",
                    provider_label=provider.label if provider is not None else "",
                    catalog_version=catalog_version,
                    positions_total=eligible_total,
                    progress_current=progress_state["current"],
                    progress_total=progress_state["total"],
                    exc=exc,
                    source_mode=source_mode.value,
                )
            raise
    if source_mode != SourcingSourceMode.PROVIDER_ONLY:
        try:
            history_lease = one_c_history_activity.acquire_sourcing()
        except OneCHistoryActivityConflict as exc:
            raise _one_c_history_http_error(exc) from exc
    try:
        dedupe_key = stable_fingerprint({
            "kind": "project_sourcing",
            "document_id": document_id,
            "document_revision": document_revision,
            "source_mode": source_mode.value,
            "provider": provider_key,
            "provider_keys": selection.provider_keys if selection is not None else None,
            "limit": max(1, min(limit, 100)),
            "rows": rows,
        })
        if selection is not None and "vseinstrumenti" in selection.provider_keys:
            revision = _manual_tender_vi_config_revision(runtime)
            if revision is None:
                raise HTTPException(400, detail={
                    "code": "MULTI_PROVIDER_UNAVAILABLE",
                    "message": "Один или несколько выбранных поставщиков недоступны.",
                })
            dedupe_key = stable_fingerprint({"base": dedupe_key, "vi_config_revision": revision})
        if selection is not None and "tstn" in selection.provider_keys:
            revision = _tstn_private_dedupe_revision(runtime)
            if revision is None:
                raise HTTPException(400, detail={
                    "code": "MULTI_PROVIDER_UNAVAILABLE",
                    "message": "Локальный каталог ТЕХНОНИКОЛЬ не готов к безопасному поиску.",
                })
            dedupe_key = stable_fingerprint({"base": dedupe_key, "tstn_config_revision": revision})
        releases = [history_lease.release] if history_lease is not None else []
        if document_id is not None:
            job = _submit_document_job(
                document_id,
                run,
                lane=SOURCING,
                owner_id=owner_id,
                kind="project_sourcing",
                dedupe_key=dedupe_key,
                release_callbacks=releases,
            )
        else:
            try:
                job = job_service.submit(
                    run,
                    lane=SOURCING,
                    kind="project_sourcing",
                    owner_id=owner_id,
                    dedupe_key=dedupe_key,
                    release_callbacks=releases,
                )
            except JobAdmissionError as exc:
                raise _job_admission_http_error(exc) from exc
        return job.public()
    except Exception:
        if history_lease is not None:
            history_lease.release()
        raise


def _assert_project_history_version(result: Any, captured_version: str | None) -> None:
    payload = _sourcing_payload(result)
    if not isinstance(payload, dict):
        raise RuntimeError("Project sourcing result has an invalid shape")
    rows = payload.get("results", [])
    if not isinstance(rows, list):
        raise RuntimeError("Project sourcing rows have an invalid shape")
    versions: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        route = row.get("route")
        if isinstance(route, dict):
            version = route.get("history_catalog_version")
            if isinstance(version, str) and version:
                versions.add(version)
    if len(versions) > 1 or (versions and versions != {captured_version}):
        raise RuntimeError("A project sourcing run returned mixed 1C history snapshots")


@app.post("/api/sourcing/search-all")
def sourcing_search_all(
    request: SourcingProjectRequest,
    user: CurrentUser = Depends(require_authenticated),
):
    rows = [dict(row) for row in request.rows]
    provider_key = request.provider
    limit = max(1, min(request.limit, 100))
    return _submit_sourcing_project_job(
        rows,
        provider_key=provider_key,
        limit=limit,
        source_mode=request.source_mode,
        provider_keys=tuple(request.providers) if request.providers is not None else None,
        owner_id=_job_owner_id(user),
    )


def _ensure_document(document_id: str) -> None:
    try:
        workspace_service.get(document_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc


class ReviewDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    page: int
    physical_refs: list[dict[str, Any]]
    decision: Literal[
        FIELD_DECISION,
        RELATION_DECISION,
        REJECT_DECISION,
        CONFIRM_FIELD_VALUE_DECISION,
        CONFIRM_FIELD_ABSENT_DECISION,
    ]
    field: str | None = None
    relation: str | None = None
    candidate_value: str | None = None
    confirmed_value: str | None = None
    target: dict[str, Any] = Field(default_factory=dict)


@app.get(
    "/api/documents/{document_id}/review",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity)],
)
def get_review_decisions(document_id: str):
    try:
        workspace = workspace_service.get(document_id)
        with document_mutation_locks.for_document(document_id):
            decisions = ReviewDecisionStore(workspace.review_decisions_path).load()
            fingerprint = _source_fingerprint(workspace)
        return {
            "document_fingerprint": fingerprint,
            "decisions": [item.model_dump(mode="json") for item in decisions if item.document_fingerprint == fingerprint],
        }
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    except ReviewDecisionLedgerCorrupt as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post(
    "/api/documents/{document_id}/review/decision",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity)],
)
def save_review_decision(document_id: str, request: ReviewDecisionRequest):
    if not request.physical_refs:
        raise HTTPException(400, "Для строки отсутствует связанное OCR-доказательство")
    try:
        workspace = workspace_service.get(document_id)
        with document_mutation_locks.for_document(document_id):
            result = workspace_service.read_json(workspace.result_path, default={})
            if not result:
                raise HTTPException(404, "Результат распознавания отсутствует")
            result, _recovered = _reconcile_review_projection_locked(workspace, result)
            current_revision = _result_revision(result)
            fingerprint = _source_fingerprint(workspace)
            decision = human_review_service.create_decision(
                result,
                document_fingerprint=fingerprint,
                page=request.page,
                physical_refs=request.physical_refs,
                decision=request.decision,
                field=request.field,
                relation=request.relation,
                candidate_value=request.candidate_value,
                confirmed_value=request.confirmed_value,
                target=request.target,
            )
            store = ReviewDecisionStore(workspace.review_decisions_path)
            updated, changed_rows, affected_pages, applied = (
                human_review_service.apply_decision_incremental(result, decision)
            )
            if not applied:
                raise ValueError("Решение больше не соответствует текущему OCR-доказательству")
            _decisions, ledger_revision, ledger_changed = store.upsert_snapshot(decision)
            canonical_changed = bool(changed_rows) or ledger_changed
            if canonical_changed:
                updated["review_ledger_revision"] = ledger_revision
                updated["review_projection_version"] = REVIEW_PROJECTION_VERSION
                updated["revision"] = current_revision + 1
                workspace_service.write_json(workspace.result_path, updated)
            else:
                updated = result
            page_statuses = updated.get("page_statuses") or {}
            changed_page_statuses = {
                key: value
                for key, value in page_statuses.items()
                if int((value or {}).get("page") or key) in affected_pages
            }
            return {
                "saved": True,
                "decision": decision.model_dump(mode="json"),
                "result_patch": {
                    "rows": changed_rows,
                    "page_statuses": changed_page_statuses,
                    "summary": updated.get("summary") or {},
                    "revision": _result_revision(updated),
                    "review_ledger_revision": int(updated.get("review_ledger_revision", ledger_revision)),
                },
            }
    except FileNotFoundError as exc:
        raise HTTPException(404, "Документ не найден") from exc
    except ReviewDecisionLedgerCorrupt as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post(
    "/api/documents/{document_id}/sourcing/search",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity)],
)
def document_sourcing_search(document_id: str, request: SourcingRowRequest):
    _ensure_document(document_id)
    return sourcing_search(request)


@app.post(
    "/api/documents/{document_id}/sourcing/search-all",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity)],
)
def document_sourcing_search_all(
    document_id: str,
    request: SourcingProjectRequest,
    user: CurrentUser = Depends(require_authenticated),
):
    _ensure_document(document_id)
    # The client sends the current selected/exportable rows, including any
    # reviewed edits.  The document id is used only to scope the operation.
    rows = [dict(row) for row in request.rows]
    return _submit_sourcing_project_job(
        rows,
        provider_key=request.provider,
        limit=max(1, min(request.limit, 100)),
        source_mode=request.source_mode,
        provider_keys=tuple(request.providers) if request.providers is not None else None,
        document_id=document_id,
        owner_id=_job_owner_id(user),
    )


@app.get(
    "/api/documents/{document_id}/sourcing/runs",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity)],
)
def list_sourcing_runs(document_id: str):
    _ensure_document(document_id)
    workspace = workspace_service.get(document_id)
    return {"runs": SourcingRunHistory(workspace.sourcing_runs_dir).list_public()}


@app.get(
    "/api/documents/{document_id}/sourcing/runs/{run_id}",
    dependencies=[Depends(require_authenticated), Depends(require_document_activity)],
)
def get_sourcing_run(document_id: str, run_id: str):
    _ensure_document(document_id)
    workspace = workspace_service.get(document_id)
    record = SourcingRunHistory(workspace.sourcing_runs_dir).get(run_id)
    if record is None or record.get("document_id") != document_id:
        raise HTTPException(404, "Запуск подбора не найден")
    return record


@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)


def cli() -> None:
    parser = argparse.ArgumentParser(description="Запуск Averon Import")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not args.no_browser:
        threading.Timer(
            1.2, lambda: webbrowser.open(f"http://{args.host}:{args.port}")
        ).start()
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    cli()
