from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import uuid

from fastapi import UploadFile

from averon_import.services.one_c_history.models import (
    FIELD_NAMES,
    ImportMappingRequest,
    ImportProfile,
    PreviewMappingRequest,
    StructurePlanCandidateRequest,
    StructurePlanConfirmationRequest,
    utc_now,
)
from averon_import.services.one_c_history.repository import OneCHistoryRepository
from averon_import.services.one_c_history.activity import OneCHistoryActivityConflict, OneCHistoryActivityRegistry
from averon_import.services.one_c_history.read_model import OneCHistoryReadError
from averon_import.services.one_c_history.xlsx_import import (
    MAX_PREVIEW_ROWS,
    MAX_UPLOAD_BYTES,
    PARSER_VERSION,
    SUPPORTED_PROFILE_PARSER_VERSIONS,
    _HEADER_ALIAS_FIELDS,
    OneCImportError,
    ParsedWorkbook,
    detect_workbook,
    header_signature,
    _header_key,
    inspect_sheet_mapping,
    parse_workbook,
)
from averon_import.services.one_c_history.structure_plan import (
    PLAN_SCHEMA_VERSION,
    PLAN_VALIDATOR_REVISION,
    PLAN_MAX_BYTES,
    QWEN_REQUEST_MAX_BYTES,
    QWEN_STRUCTURE_SYSTEM_PROMPT,
    build_qwen_structure_context,
    complete_qwen_structure_candidate,
    inspect_interpretation_plan_source,
    interpretation_plan_sha256,
    plan_review_summary,
    qwen_plan_contract,
    reparse_confirmed_interpretation_plan,
)


PREVIEW_TTL_SECONDS = 20 * 60
MAX_PENDING_PREVIEWS = 3  # Compatibility name for the per-user limit.
MAX_PENDING_PREVIEWS_PER_USER = 3
MAX_PENDING_PREVIEWS_TOTAL = 20
UPLOAD_CHUNK_BYTES = 1024 * 1024
MAX_QWEN_ATTEMPTS_PER_PREVIEW = 2
GROUP_MAPPING_FIELDS = frozenset({
    "item_code", "item_name", "unit", "article", "manufacturer", "characteristic",
    "supplier_code", "supplier_inn", "vat_rate", "currency", "organization",
})
HIERARCHICAL_EVENT_MAPPING_FIELDS = frozenset(FIELD_NAMES) - {"item_name"}


def _active_header_ambiguities(layout_type: str, ambiguities: dict) -> dict[str, dict[str, list[int]]]:
    group_fields = GROUP_MAPPING_FIELDS if layout_type == "hierarchical_grouped" else frozenset()
    event_fields = HIERARCHICAL_EVENT_MAPPING_FIELDS if layout_type == "hierarchical_grouped" else frozenset(FIELD_NAMES)
    return {
        role: {
            field: indexes
            for field, indexes in ambiguities.get(role, {}).items()
            if field in active_fields
        }
        for role, active_fields in (("group", group_fields), ("event", event_fields))
    }


class _PendingPreview:
    def __init__(self, *, preview_id: str, path: Path, filename: str, file_sha256: str, file_size_bytes: int, detected: dict, profile_id: str | None, profile_revision: int | None, profile_mapping_key: str | None, expires_at: float, mapping_required: bool, owner_key: str | None = None, profile_selection_required: bool = False, organization_currency: str | None = None):
        self.preview_id = preview_id
        self.path = path
        self.filename = filename
        self.file_sha256 = file_sha256
        self.file_size_bytes = file_size_bytes
        self.detected = detected
        self.base_detected = deepcopy(detected)
        self.profile_id = profile_id
        self.profile_revision = profile_revision
        self.profile_mapping_key = profile_mapping_key
        self.expires_at = expires_at
        self.created_at = time.monotonic()
        self.mapping_required = mapping_required
        self.base_mapping_required = mapping_required
        self.owner_key = owner_key
        self.profile_selection_required = profile_selection_required
        self.organization_currency = organization_currency
        self.structure_plan_required = False
        self.structure_plan_candidate: dict | None = None
        self.structure_plan_sha256: str | None = None
        self.structure_ai_attempts = 0
        self.structure_confirmation: _TrustedStructureConfirmation | None = None
        self.analysis_key: str | None = None
        self.analysis_lock = threading.Lock()


@dataclass(frozen=True, slots=True)
class _TrustedStructureConfirmation:
    operation_id: str
    actor_identity: str
    actor_user_id: str | None
    actor_username: str
    actor_role: str
    source_sha256: str
    plan_sha256: str
    schema_version: int
    parser_version: int
    validator_revision: int
    sheet_name: str
    scope: str
    capability: str
    confirmed_at: str


class OneCHistoryImportService:
    """Coordinates bounded previews and atomic activation of 1C history snapshots."""

    def __init__(
        self,
        repository: OneCHistoryRepository,
        activity_registry: OneCHistoryActivityRegistry | None = None,
        *,
        structure_ai_provider_factory=None,
        structure_ai_enabled=False,
    ):
        self.repository = repository
        self.temp_root = repository.root / ".pending"
        self.temp_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            self.temp_root.chmod(0o700)
        except OSError:
            pass
        self._pending: dict[str, _PendingPreview] = {}
        self.structure_ai_provider_factory = structure_ai_provider_factory
        self.structure_ai_enabled = structure_ai_enabled
        # Organization currency provider: applied only when the workbook has no
        # usable source currency evidence (company_default provenance).
        self.organization_currency_provider = None
        self._lock = threading.RLock()
        self._import_lock = threading.Lock()
        self._structure_ai_provider_lock = threading.Lock()
        self.activity_registry = activity_registry or OneCHistoryActivityRegistry()
        self._remove_stale_temp_files(include_normalized=True)

    def _remove_stale_temp_files(self, *, include_normalized: bool = False) -> None:
        now = time.time()
        active = {record.path.resolve() for record in self._pending.values()}
        paths = list(self.temp_root.glob("pending-*.xlsx"))
        if include_normalized:
            paths.extend(self.temp_root.glob("averon-onec-normalized-*.xlsx"))
        for path in paths:
            try:
                if path.resolve() not in active and now - path.stat().st_mtime > PREVIEW_TTL_SECONDS:
                    path.unlink(missing_ok=True)
            except OSError:
                continue

    def _organization_currency(self) -> str | None:
        provider = self.organization_currency_provider
        if provider is None:
            return None
        try:
            value = provider() if callable(provider) else provider
        except Exception:
            return None
        return value if isinstance(value, str) and value.strip() else None

    def _prune_previews(self, owner_key: str | None = None) -> None:
        now = time.monotonic()
        expired = [key for key, value in self._pending.items() if value.expires_at <= now]
        for key in expired:
            record = self._pending.get(key)
            if record is None or not record.analysis_lock.acquire(blocking=False):
                continue
            try:
                self._pending.pop(key, None)
                record.path.unlink(missing_ok=True)
            finally:
                record.analysis_lock.release()
        if owner_key is not None:
            owner_previews = sorted(
                ((key, value) for key, value in self._pending.items() if value.owner_key == owner_key),
                key=lambda item: item[1].created_at,
            )
            while len(owner_previews) >= MAX_PENDING_PREVIEWS_PER_USER:
                key, record = owner_previews.pop(0)
                if not record.analysis_lock.acquire(blocking=False):
                    raise OneCImportError("Достигнут предел подготовленных отчётов. Завершите текущую проверку и повторите загрузку.")
                try:
                    self._pending.pop(key, None)
                    record.path.unlink(missing_ok=True)
                finally:
                    record.analysis_lock.release()
        self._remove_stale_temp_files()

    @staticmethod
    def _safe_filename(filename: str | None) -> str:
        name = Path(str(filename or "report.xlsx").replace("\\", "/")).name
        cleaned = "".join(char for char in name if char.isprintable() and char not in "<>:\"|?*")
        if not cleaned.lower().endswith(".xlsx"):
            raise OneCImportError("Загрузите файл в формате .xlsx.")
        if len(cleaned) > 255:
            raise OneCImportError("Имя файла слишком длинное.")
        return cleaned or "report.xlsx"

    async def create_preview(self, upload: UploadFile, *, profile_id: str | None = None, owner_key: str | None = None) -> dict:
        path: Path | None = None
        retained = False
        preview_id: str | None = None
        try:
            filename = self._safe_filename(upload.filename)
            effective_organization_currency = self._organization_currency()
            with self._lock:
                self._prune_previews()
                owner_count = sum(item.owner_key == owner_key for item in self._pending.values())
                if len(self._pending) >= MAX_PENDING_PREVIEWS_TOTAL and owner_count < MAX_PENDING_PREVIEWS_PER_USER:
                    raise OneCImportError("Слишком много подготовленных отчётов. Повторите загрузку позже.")
            fd, temp_name = tempfile.mkstemp(prefix="pending-", suffix=".xlsx", dir=self.temp_root)
            path = Path(temp_name)
            digest = hashlib.sha256()
            size = 0
            with os.fdopen(fd, "wb") as destination:
                while chunk := await upload.read(UPLOAD_CHUNK_BYTES):
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise OneCImportError("Размер XLSX превышает допустимый предел 25 МБ.")
                    digest.update(chunk)
                    destination.write(chunk)
                destination.flush()
                os.fsync(destination.fileno())
            if size == 0:
                raise OneCImportError("Файл XLSX пуст.")
            detected = await asyncio.to_thread(detect_workbook, path)
            file_sha256 = digest.hexdigest()
            selected_profile: ImportProfile | None = None
            profile_to_apply: ImportProfile | None = None
            profile_revision: int | None = None
            incompatible_profile = False
            profile_selection_required = False
            if profile_id:
                requested_profile = self.repository.profile(profile_id)
                if requested_profile is None:
                    raise OneCImportError("Профиль импорта не найден.")
                incompatible_profile = not (
                    requested_profile.sheet_name == detected["sheet_name"]
                    and requested_profile.header_signature == detected["header_signature"]
                    and requested_profile.parser_version in SUPPORTED_PROFILE_PARSER_VERSIONS
                )
                if incompatible_profile:
                    requested_profile = None
                else:
                    selected_profile = requested_profile
                    profile_to_apply = requested_profile
            else:
                compatible_profiles = self.repository.compatible_profiles(
                    sheet_name=detected["sheet_name"], signature=detected["header_signature"]
                )
                if len(compatible_profiles) == 1:
                    selected_profile = profile_to_apply = compatible_profiles[0]
                elif compatible_profiles:
                    semantic_keys = {self._profile_semantic_key(profile) for profile in compatible_profiles}
                    if len(semantic_keys) == 1:
                        # The mapping is unambiguous, but no individual profile
                        # was explicitly selected, so do not claim provenance.
                        profile_to_apply = compatible_profiles[0]
                    else:
                        profile_selection_required = True
                else:
                    incompatible_profile = bool(self.repository.profiles_for_sheet(detected["sheet_name"]))

            if profile_to_apply:
                detected["layout_type"] = profile_to_apply.layout_type
                old_profile_bridge = profile_to_apply.parser_version == 1 and PARSER_VERSION >= 2
                detected_warehouse = detected.get("event_field_mapping", {}).get("warehouse")
                old_group_mapping = profile_to_apply.group_field_mapping or profile_to_apply.field_mapping
                old_event_mapping = profile_to_apply.event_field_mapping or profile_to_apply.field_mapping
                detected["group_field_mapping"] = (
                    {key: old_group_mapping.get(key) for key in FIELD_NAMES}
                    if profile_to_apply.layout_type == "hierarchical_grouped"
                    else {key: None for key in FIELD_NAMES}
                )
                detected["event_field_mapping"] = {key: old_event_mapping.get(key) for key in FIELD_NAMES}
                if old_profile_bridge:
                    if "warehouse" not in old_event_mapping and not detected.get("warehouse_header_ambiguous"):
                        detected["event_field_mapping"]["warehouse"] = detected_warehouse
                    detected["group_field_mapping"]["warehouse"] = None
                detected["field_mapping"] = dict(detected["event_field_mapping"])
                detected["item_name_parse_strategy"] = profile_to_apply.item_name_parse_strategy
            ambiguities = _active_header_ambiguities(
                detected["layout_type"],
                detected.get("ambiguous_header_fields", {"group": {}, "event": {}}),
            )
            has_ambiguous_headers = any(bool(ambiguities.get(role)) for role in ("group", "event"))
            legacy_ambiguous_profile = bool(
                has_ambiguous_headers
                and profile_to_apply is not None
                and profile_to_apply.parser_version < PARSER_VERSION
            )
            if legacy_ambiguous_profile:
                for field in ambiguities.get("event", {}):
                    detected["event_field_mapping"][field] = None
                for field in ambiguities.get("group", {}):
                    detected["group_field_mapping"][field] = None
                detected["field_mapping"] = dict(detected["event_field_mapping"])
            profile_maps_ambiguities = all(
                mapping.get(field) in indexes
                for role, mapping in (
                    ("group", detected["group_field_mapping"]),
                    ("event", detected["event_field_mapping"]),
                )
                for field, indexes in ambiguities.get(role, {}).items()
            )
            trusted_ambiguous_profile = bool(
                profile_to_apply is not None
                and profile_to_apply.parser_version >= PARSER_VERSION
                and profile_maps_ambiguities
            )
            if selected_profile:
                profile_revision = selected_profile.revision
            group_mapping = detected["group_field_mapping"]
            event_mapping = detected["event_field_mapping"]
            mapping_required = profile_selection_required or incompatible_profile or (
                (group_mapping.get("item_name") is None if detected["layout_type"] == "hierarchical_grouped" else event_mapping.get("item_name") is None)
                or not any(
                event_mapping.get(name) is not None
                for name in ("quantity", "reported_unit_price_gross", "amount_gross")
                )
            ) or (detected.get("warehouse_header_ambiguous") and event_mapping.get("warehouse") is None) or (
                has_ambiguous_headers and not trusted_ambiguous_profile
            )
            has_any_mapping = any(value is not None for value in (*group_mapping.values(), *event_mapping.values()))
            structure_ai_conflict = has_ambiguous_headers or bool(detected.get("warehouse_header_ambiguous"))
            has_recognized_headers = any(
                _HEADER_ALIAS_FIELDS.get(_header_key(value))
                for value in (*detected.get("group_headers", ()), *detected.get("headers", ()))
            )
            structure_plan_required = bool(
                profile_to_apply is None
                and not profile_selection_required
                and not incompatible_profile
                and not structure_ai_conflict
                and (
                    not any(value is not None for value in event_mapping.values())
                    or (mapping_required and (has_any_mapping or has_recognized_headers))
                )
            )
            parsed = None
            if not mapping_required:
                parsed = await asyncio.to_thread(
                    parse_workbook,
                    path,
                    filename=filename,
                    file_sha256=file_sha256,
                    sheet_name=detected["sheet_name"],
                    header_row=detected["header_row"],
                    headers=detected["headers"],
                    layout_type=detected["layout_type"],
                    field_mapping=event_mapping,
                    item_name_parse_strategy=detected["item_name_parse_strategy"],
                    group_header_row=detected.get("group_header_row"),
                    event_header_row=detected.get("event_header_row"),
                    group_headers=detected.get("group_headers"),
                    group_field_mapping=group_mapping,
                    event_field_mapping=event_mapping,
                    group_header_signature=detected.get("group_header_signature"),
                    event_header_signature=detected.get("event_header_signature"),
                    organization_currency=effective_organization_currency,
                )
            preview_id = uuid.uuid4().hex
            with self._lock:
                self._prune_previews(owner_key)
                if len(self._pending) >= MAX_PENDING_PREVIEWS_TOTAL:
                    raise OneCImportError("Слишком много подготовленных отчётов. Повторите загрузку позже.")
                self._pending[preview_id] = _PendingPreview(
                    preview_id=preview_id,
                    path=path,
                    filename=filename,
                    file_sha256=file_sha256,
                    file_size_bytes=size,
                    detected=detected,
                    profile_id=selected_profile.profile_id if selected_profile else None,
                    profile_revision=profile_revision,
                    profile_mapping_key=self._analysis_key(detected) if selected_profile else None,
                    expires_at=time.monotonic() + PREVIEW_TTL_SECONDS,
                    mapping_required=mapping_required,
                    owner_key=owner_key,
                    profile_selection_required=profile_selection_required,
                    organization_currency=effective_organization_currency,
                )
                record = self._pending[preview_id]
                record.structure_plan_required = structure_plan_required
                retained = True
            if parsed is not None:
                record.analysis_key = self._analysis_key(detected)
            return self._preview_payload(record, parsed, size)
        except Exception as exc:
            if path is not None:
                path.unlink(missing_ok=True)
            if preview_id is not None:
                with self._lock:
                    self._pending.pop(preview_id, None)
            self.repository.record_attempt("failed", error_code=getattr(exc, "code", "PREVIEW_FAILED"))
            if isinstance(exc, OneCImportError):
                raise
            raise OneCImportError("Не удалось подготовить предпросмотр XLSX.") from exc
        finally:
            if not retained and path is not None:
                path.unlink(missing_ok=True)
            await upload.close()

    @staticmethod
    def _analysis_key(detected: dict) -> str:
        payload = {
            "sheet_name": detected["sheet_name"],
            "header_row": detected["header_row"],
            "layout_type": detected["layout_type"],
            "field_mapping": detected["field_mapping"],
            "group_header_row": detected.get("group_header_row"),
            "event_header_row": detected.get("event_header_row"),
            "group_headers": detected.get("group_headers", []),
            "group_field_mapping": detected.get("group_field_mapping", {}),
            "event_field_mapping": detected.get("event_field_mapping", detected["field_mapping"]),
            "group_header_signature": detected.get("group_header_signature"),
            "event_header_signature": detected.get("event_header_signature"),
            "item_name_parse_strategy": detected["item_name_parse_strategy"],
            "ambiguous_header_fields": detected.get("ambiguous_header_fields", {}),
            "warehouse_header_ambiguous": bool(detected.get("warehouse_header_ambiguous")),
        }
        if detected.get("structure_plan_sha256") is not None:
            payload["structure_plan_sha256"] = detected["structure_plan_sha256"]
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    @staticmethod
    def _normalized_mapping(mapping: dict | None) -> dict[str, int | None]:
        return {field: mapping.get(field) if mapping else None for field in FIELD_NAMES}

    @classmethod
    def _profile_semantic_key(cls, profile: ImportProfile) -> str:
        event_mapping = profile.event_field_mapping or profile.field_mapping
        group_mapping = profile.group_field_mapping or profile.field_mapping
        payload = {
            "layout_type": profile.layout_type,
            "group_field_mapping": cls._normalized_mapping(group_mapping) if profile.layout_type == "hierarchical_grouped" else None,
            "event_field_mapping": cls._normalized_mapping(event_mapping),
            "item_name_parse_strategy": profile.item_name_parse_strategy,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    @classmethod
    def _semantic_import_fingerprint(cls, detected: dict, events: list | None = None) -> str:
        layout_type = detected["layout_type"]
        event_mapping = cls._normalized_mapping(
            detected.get("event_field_mapping", detected.get("field_mapping"))
        )
        group_mapping = (
            cls._normalized_mapping(detected.get("group_field_mapping"))
            if layout_type == "hierarchical_grouped" else None
        )
        payload = {
            "sheet_name": detected["sheet_name"],
            "layout_type": layout_type,
            "group_header_row": detected.get("group_header_row") if layout_type == "hierarchical_grouped" else None,
            "event_header_row": detected.get("event_header_row") or detected.get("header_row"),
            "group_field_mapping": group_mapping,
            "event_field_mapping": event_mapping,
            "flat_field_mapping": event_mapping if layout_type == "flat" else None,
            "item_name_parse_strategy": detected["item_name_parse_strategy"],
            "group_header_signature": detected.get("group_header_signature") if layout_type == "hierarchical_grouped" else None,
            "event_header_signature": detected.get("event_header_signature") or detected.get("header_signature"),
            "parser_version": PARSER_VERSION,
        }
        if detected.get("structure_plan_sha256") is not None:
            payload["structure_plan_sha256"] = detected["structure_plan_sha256"]
            payload["structure_scope"] = detected.get("structure_scope")
        if events is not None:
            warehouse_rows = [
                [int(event.source_row), event.source_facts.get("warehouse")]
                for event in sorted(events, key=lambda item: int(item.source_row))
                if isinstance(getattr(event, "source_facts", None), dict)
            ]
            payload["event_warehouse_evidence_sha256"] = hashlib.sha256(json.dumps(
                warehouse_rows, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")).hexdigest()
            currency_rows = [
                [
                    int(event.source_row),
                    event.source_facts.get("currency_code"),
                    event.source_facts.get("currency_basis"),
                    event.source_facts.get("organization_currency"),
                ]
                for event in sorted(events, key=lambda item: int(item.source_row))
                if isinstance(getattr(event, "source_facts", None), dict)
                and event.source_facts.get("currency_default_applied") is True
            ]
            if currency_rows:
                payload["organization_currency_evidence_sha256"] = hashlib.sha256(json.dumps(
                    currency_rows, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")).hexdigest()
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _preview_payload(self, record: _PendingPreview, parsed: ParsedWorkbook | None, size: int | None = None) -> dict:
        detected = record.detected
        warnings = list(parsed.warnings) if parsed is not None else []
        ambiguities = _active_header_ambiguities(
            detected["layout_type"],
            detected.get("ambiguous_header_fields", {"group": {}, "event": {}}),
        )
        if record.profile_selection_required:
            warnings.insert(0, {
                "code": "multiple_compatible_profiles",
                "count": 1,
                "message": "Найдено несколько совместимых профилей. Выберите профиль импорта.",
            })
        elif record.mapping_required and any(
            bool(ambiguities.get(role))
            for role in ("group", "event")
        ):
            warnings.insert(0, {
                "code": "ambiguous_headers",
                "count": sum(
                    len(ambiguities.get(role, {}))
                    for role in ("group", "event")
                ),
                "message": "Повторяются заголовки значимых полей. Выберите нужные столбцы вручную и проверьте сопоставление.",
            })
        elif record.mapping_required:
            warnings.insert(0, {
                "code": "mapping_required",
                "count": 1,
                "message": "Проверьте строку заголовков и сопоставьте наименование и хотя бы одно числовое поле отчёта.",
            })
        return {
                "preview_id": record.preview_id,
                "filename": record.filename,
                "file_size_bytes": record.file_size_bytes if size is None else size,
                "sha256": record.file_sha256,
                "sheet_names": detected["sheet_names"],
                "sheet_name": detected["sheet_name"],
                "header_row": detected["header_row"],
                "group_header_row": detected.get("group_header_row"),
                "event_header_row": detected.get("event_header_row"),
                "headers": detected["headers"],
                "group_headers": detected.get("group_headers", []),
                "header_signature": detected["header_signature"],
                "group_header_signature": detected.get("group_header_signature"),
                "event_header_signature": detected.get("event_header_signature"),
                "layout_type": detected["layout_type"],
                "field_mapping": detected["field_mapping"],
                "group_field_mapping": detected.get("group_field_mapping", {}),
                "event_field_mapping": detected.get("event_field_mapping", detected["field_mapping"]),
                "ambiguous_header_fields": detected.get("ambiguous_header_fields", {"group": {}, "event": {}}),
                "warehouse_header_ambiguous": bool(detected.get("warehouse_header_ambiguous")),
                "structure_plan_required": record.structure_plan_required,
                "structure_plan_confirmed": record.structure_confirmation is not None,
                "structure_ai": self.structure_ai_status(),
                "organization_currency": record.organization_currency,
                "item_name_parse_strategy": detected["item_name_parse_strategy"],
                "mapping_profile_id": record.profile_id,
                "profile_mapping_required": record.mapping_required,
                "mapping_required": record.mapping_required,
                "expires_in_seconds": PREVIEW_TTL_SECONDS,
                "summary": ({**parsed.summary(), "warnings": warnings[:5], "warning_count": len(warnings)} if parsed is not None else {"warnings": warnings[:5], "warning_count": len(warnings)}),
                "sample": parsed.sample()[:MAX_PREVIEW_ROWS] if parsed is not None else [],
            }

    def structure_ai_status(self) -> dict[str, object]:
        try:
            enabled = self.structure_ai_enabled() if callable(self.structure_ai_enabled) else self.structure_ai_enabled
            if enabled is not True:
                return {"enabled": False, "available": False, "status": "disabled"}
            if self.structure_ai_provider_factory is None:
                return {"enabled": True, "available": False, "status": "not_configured"}
            provider = self.structure_ai_provider_factory()
            configured = bool(getattr(provider, "configured", False))
            return {
                "enabled": True,
                "available": configured,
                "status": "available" if configured else "not_configured",
                "provider": str(getattr(provider, "key", "yandex")),
                "model": str(getattr(provider, "model", "")) if configured else "",
            }
        except Exception:
            return {"enabled": bool(self.structure_ai_enabled), "available": False, "status": "not_configured"}

    async def inspect_preview_sheet(
        self,
        preview_id: str,
        sheet_name: str,
        header_row: int | None = None,
        *,
        group_header_row: int | None = None,
        event_header_row: int | None = None,
        owner_key: str | None = None,
    ) -> dict:
        with self._lock:
            self._prune_previews()
            record = self._pending.get(preview_id)
        if record is None or record.owner_key != owner_key:
            raise OneCImportError("Предпросмотр истёк или уже использован. Загрузите файл повторно.")
        acquired = await asyncio.to_thread(record.analysis_lock.acquire)
        try:
            result = await asyncio.to_thread(
                inspect_sheet_mapping,
                record.path,
                sheet_name,
                group_header_row=group_header_row,
                event_header_row=event_header_row or header_row,
            )
            return {
                "sheet_names": record.detected["sheet_names"],
                "sheet_name": sheet_name,
                **{key: result[key] for key in (
                    "header_row", "group_header_row", "event_header_row", "headers",
                    "group_headers", "field_mapping", "group_field_mapping",
                    "event_field_mapping", "group_header_signature",
                    "event_header_signature", "header_signature", "layout_type", "ambiguous_header_fields",
                    "item_name_parse_strategy", "warehouse_header_ambiguous",
                )},
            }
        finally:
            if acquired:
                record.analysis_lock.release()

    @staticmethod
    def _authorized_actor(
        owner_key: str | None,
        actor: dict[str, str | None] | None,
        can_import_history: bool,
    ) -> tuple[str, str | None, str, str]:
        if can_import_history is not True or not owner_key or not isinstance(actor, dict):
            raise PermissionError("Недостаточно прав для подтверждения структуры импорта 1С.")
        user_id = str(actor.get("user_id") or "")[:128] or None
        username = str(actor.get("username") or "")[:128]
        role = str(actor.get("role") or "")[:20]
        if role not in {"admin", "user"} or (not user_id and not username):
            raise PermissionError("Не удалось установить авторизованного пользователя импорта 1С.")
        identity = f"id:{user_id}" if user_id else f"username:{username.casefold()}"
        return identity, user_id, username, role

    @staticmethod
    def _detected_from_structure_plan(
        record: _PendingPreview, payload: dict, inspection: dict,
    ) -> dict:
        first = inspection["_parser_sections"][0]
        group_rows = list(first["group_header_rows"])
        event_rows = list(first["event_header_rows"])
        group_headers = list(first["group_headers"])
        event_headers = list(first["event_headers"])
        event_mapping = dict(first["event_field_mapping"])
        group_mapping = dict(first["group_field_mapping"])
        group_signature = header_signature(group_headers) if group_rows else None
        event_signature = header_signature(event_headers)
        combined_signature = (
            hashlib.sha256(json.dumps(
                [group_signature, event_signature], separators=(",", ":"),
            ).encode()).hexdigest()
            if group_rows and group_rows[-1] != event_rows[-1]
            else event_signature
        )
        detected = deepcopy(record.base_detected)
        detected.update({
            "sheet_name": payload["sheet_name"],
            "header_row": event_rows[-1],
            "group_header_row": group_rows[-1] if group_rows else None,
            "event_header_row": event_rows[-1],
            "headers": event_headers,
            "group_headers": group_headers,
            "layout_type": first["layout_type"],
            "field_mapping": event_mapping,
            "group_field_mapping": group_mapping,
            "event_field_mapping": event_mapping,
            "group_header_signature": group_signature,
            "event_header_signature": event_signature,
            "header_signature": combined_signature,
            "ambiguous_header_fields": {"group": {}, "event": {}},
            "item_name_parse_strategy": "none",
            "warehouse_header_ambiguous": False,
            "structure_plan_sha256": inspection["plan_sha256"],
            "structure_scope": payload["scope"],
            "structure_plan_schema_version": payload["schema_version"],
            "structure_plan_validator_revision": PLAN_VALIDATOR_REVISION,
        })
        return detected

    async def inspect_structure_plan_candidate(
        self,
        preview_id: str,
        request: StructurePlanCandidateRequest,
        *,
        owner_key: str | None,
        actor: dict[str, str | None] | None,
        can_import_history: bool,
    ) -> dict:
        self._authorized_actor(owner_key, actor, can_import_history)
        pending = self._get_preview(preview_id, owner_key)
        try:
            return await self._inspect_structure_plan_candidate_locked(
                preview_id, pending, request.candidate,
            )
        finally:
            pending.analysis_lock.release()

    async def _inspect_structure_plan_candidate_locked(
        self, preview_id: str, pending: _PendingPreview, candidate: dict,
    ) -> dict:
        # Any replacement candidate invalidates a previous confirmation before validation.
        pending.structure_plan_candidate = None
        pending.structure_plan_sha256 = None
        pending.structure_confirmation = None
        pending.structure_plan_required = True
        pending.detected = deepcopy(pending.base_detected)
        pending.mapping_required = pending.base_mapping_required
        pending.analysis_key = None
        result = await asyncio.to_thread(
            inspect_interpretation_plan_source,
            pending.path,
            candidate,
            expected_source_sha256=pending.file_sha256,
        )
        parser_sections = result.get("_parser_sections")
        result.pop("_parser_sections", None)
        if result.get("status") != "candidate_verified_for_human_confirmation":
            return result
        plan_digest = interpretation_plan_sha256(candidate)
        if plan_digest is None:
            return {
                "status": "rejected", "reasons": ["invalid_or_overcomplex_interpretation_plan"],
                "snapshot_activation_allowed": False,
            }
        review_sections = await asyncio.to_thread(
            plan_review_summary,
            pending.path,
            candidate,
            {"_parser_sections": parser_sections},
            expected_source_sha256=pending.file_sha256,
        )
        pending.structure_plan_candidate = deepcopy(candidate)
        pending.structure_plan_sha256 = plan_digest
        self._extend_preview_ttl(preview_id, pending)
        full_workbook_scope = (
            pending.base_detected.get("sheet_names") == [candidate.get("sheet_name")]
        )
        return {
            **result,
            "preview_id": preview_id,
            "plan_sha256": plan_digest,
            "operation_id": preview_id,
            "full_workbook_scope_available": full_workbook_scope,
            "review_sections": review_sections,
            "human_confirmation_required": True,
            "snapshot_activation_allowed": False,
        }

    async def analyze_structure_with_ai(
        self,
        preview_id: str,
        *,
        owner_key: str | None,
        actor: dict[str, str | None] | None,
        can_import_history: bool,
    ) -> dict:
        self._authorized_actor(owner_key, actor, can_import_history)
        try:
            pending = self._get_preview(preview_id, owner_key)
        except OneCHistoryActivityConflict:
            return {
                "status": "already_running", "snapshot_activation_allowed": False,
                "message": "Анализ структуры уже выполняется.",
            }
        provider_slot = False
        try:
            if not pending.structure_plan_required:
                return {"status": "not_required", "snapshot_activation_allowed": False}
            if pending.structure_confirmation is not None:
                return {"status": "structure_already_confirmed", "snapshot_activation_allowed": False}
            if pending.structure_plan_candidate is not None:
                return await self._inspect_structure_plan_candidate_locked(
                    preview_id, pending, deepcopy(pending.structure_plan_candidate),
                )
            if pending.structure_ai_attempts >= MAX_QWEN_ATTEMPTS_PER_PREVIEW:
                return {"status": "attempt_limit", "snapshot_activation_allowed": False}
            status = self.structure_ai_status()
            if status.get("enabled") is not True:
                return {"status": "disabled", "snapshot_activation_allowed": False}
            if status.get("available") is not True or self.structure_ai_provider_factory is None:
                return {"status": "unavailable", "snapshot_activation_allowed": False}
            if pending.base_detected.get("sheet_names") != [pending.base_detected.get("sheet_name")]:
                return {
                    "status": "unsupported", "reason": "multi_sheet_scope_not_supported",
                    "snapshot_activation_allowed": False,
                }
            context_result = await asyncio.to_thread(
                build_qwen_structure_context,
                pending.path,
                expected_source_sha256=pending.file_sha256,
            )
            if context_result.get("status") != "ready":
                return {
                    "status": context_result.get("status", "review"),
                    "reason": context_result.get("reason", "structural_context_unavailable"),
                    "snapshot_activation_allowed": False,
                }
            context_text = json.dumps(
                {"contract": qwen_plan_contract(), "context": context_result["context"]},
                ensure_ascii=False, separators=(",", ":"),
            )
            if len(context_text.encode("utf-8")) > QWEN_REQUEST_MAX_BYTES:
                return {"status": "review", "reason": "bounded_provider_input_exceeded", "snapshot_activation_allowed": False}
            provider = self.structure_ai_provider_factory()
            if not bool(getattr(provider, "configured", False)):
                return {"status": "unavailable", "snapshot_activation_allowed": False}
            messages = [
                {"role": "system", "content": QWEN_STRUCTURE_SYSTEM_PROMPT},
                {"role": "user", "content": (
                    "Структурный контракт и производные признаки исходной книги "
                    "(исходные значения ячеек, исходные заголовки и имена листов не передаются):\n"
                    + context_text
                )},
            ]
            if len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > QWEN_REQUEST_MAX_BYTES:
                return {"status": "review", "reason": "bounded_provider_input_exceeded", "snapshot_activation_allowed": False}
            if not self._structure_ai_provider_lock.acquire(blocking=False):
                return {"status": "provider_busy", "snapshot_activation_allowed": False}
            provider_slot = True
            pending.structure_ai_attempts += 1
            call = asyncio.create_task(asyncio.to_thread(
                provider.complete,
                messages,
                response_format={"type": "json_object"},
                reasoning_effort="none",
            ))
            try:
                raw = await asyncio.shield(call)
            except asyncio.CancelledError:
                # Keep the per-preview lock until the bounded HTTP adapter returns.
                try:
                    await asyncio.shield(call)
                except Exception:
                    pass
                raise
            if not isinstance(raw, str) or len(raw.encode("utf-8")) > PLAN_MAX_BYTES:
                return {"status": "rejected", "reason": "ai_response_too_large_or_invalid", "snapshot_activation_allowed": False}
            try:
                candidate = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                return {"status": "rejected", "reason": "ai_response_invalid_json", "snapshot_activation_allowed": False}
            candidate = complete_qwen_structure_candidate(
                candidate,
                pending.file_sha256,
                sheet_identifier=context_result["context"]["sheet_identifier"],
                selected_sheet_name=context_result["sheet_name"],
            )
            if candidate is None:
                return {"status": "rejected", "reason": "ai_response_invalid_contract", "snapshot_activation_allowed": False}
            with self._lock:
                current = self._pending.get(preview_id)
            if current is not pending or time.monotonic() >= pending.expires_at:
                return {"status": "expired", "snapshot_activation_allowed": False}
            current_status = self.structure_ai_status()
            if current_status.get("enabled") is not True:
                return {"status": "disabled", "snapshot_activation_allowed": False}
            if (
                current_status.get("available") is not True
                or current_status.get("provider") != getattr(provider, "key", "yandex")
                or current_status.get("model") != getattr(provider, "model", "")
            ):
                return {"status": "configuration_changed", "snapshot_activation_allowed": False}
            result = await self._inspect_structure_plan_candidate_locked(preview_id, pending, candidate)
            if result.get("status") == "candidate_verified_for_human_confirmation":
                result["provider"] = str(getattr(provider, "key", "yandex"))
                result["model"] = str(getattr(provider, "model", ""))
                result["context_bytes"] = context_result["context_bytes"]
            return result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Do not expose provider diagnostics, request details, or workbook text.
            category = str(getattr(exc, "category", "")).casefold()
            status = "timeout" if category == "timeout" or isinstance(exc, TimeoutError) else "unavailable"
            return {"status": status, "snapshot_activation_allowed": False}
        finally:
            if provider_slot:
                self._structure_ai_provider_lock.release()
            pending.analysis_lock.release()

    async def confirm_structure_plan(
        self,
        preview_id: str,
        request: StructurePlanConfirmationRequest,
        *,
        owner_key: str | None,
        actor: dict[str, str | None] | None,
        can_import_history: bool,
    ) -> dict:
        actor_identity, actor_user_id, actor_username, actor_role = self._authorized_actor(
            owner_key, actor, can_import_history,
        )
        if request.confirmed is not True:
            raise OneCImportError("Требуется отдельное подтверждение структурной интерпретации.")
        pending = self._get_preview(preview_id, owner_key)
        try:
            plan = pending.structure_plan_candidate
            plan_sha256 = pending.structure_plan_sha256
            if (
                plan is None or plan_sha256 is None
                or request.source_sha256 != pending.file_sha256
                or request.plan_sha256 != plan_sha256
                or plan.get("source_sha256") != pending.file_sha256
                or interpretation_plan_sha256(plan) != plan_sha256
            ):
                raise OneCImportError("Подтверждение не совпадает с текущим файлом и планом предпросмотра.")
            sheet_names = pending.base_detected.get("sheet_names")
            if sheet_names != [plan.get("sheet_name")]:
                raise OneCImportError(
                    "Активация плана заблокирована: проверен только выбранный лист, а полнота всей книги не доказана."
                )
            inspection, parsed = await asyncio.to_thread(
                reparse_confirmed_interpretation_plan,
                pending.path,
                plan,
                expected_source_sha256=request.source_sha256,
                expected_plan_sha256=request.plan_sha256,
                filename=pending.filename,
                organization_currency=pending.organization_currency,
            )
            if inspection.get("status") != "candidate_verified_for_human_confirmation" or parsed is None:
                reasons = inspection.get("reasons") or ["Повторная проверка плана не пройдена."]
                raise OneCImportError(" ".join(str(reason) for reason in reasons))
            confirmation = _TrustedStructureConfirmation(
                operation_id=preview_id,
                actor_identity=actor_identity,
                actor_user_id=actor_user_id,
                actor_username=actor_username,
                actor_role=actor_role,
                source_sha256=request.source_sha256,
                plan_sha256=request.plan_sha256,
                schema_version=plan["schema_version"],
                parser_version=plan["parser_version"],
                validator_revision=PLAN_VALIDATOR_REVISION,
                sheet_name=plan["sheet_name"],
                scope=plan["scope"],
                capability="one_c_history_import",
                confirmed_at=utc_now(),
            )
            self.repository.record_attempt(
                "structure_confirmed", file_sha256=pending.file_sha256, actor=actor,
            )
            pending.structure_confirmation = confirmation
            pending.detected = self._detected_from_structure_plan(pending, plan, inspection)
            pending.mapping_required = False
            pending.profile_selection_required = False
            pending.profile_id = None
            pending.profile_revision = None
            pending.profile_mapping_key = None
            pending.analysis_key = self._analysis_key(pending.detected)
            self._extend_preview_ttl(preview_id, pending)
            role_counts: dict[str, int] = {}
            for row in parsed.row_ledger:
                role_counts[row.role] = role_counts.get(row.role, 0) + 1
            return {
                "status": "structure_confirmed_for_import_review",
                "operation_id": preview_id,
                "source_sha256": confirmation.source_sha256,
                "plan_sha256": confirmation.plan_sha256,
                "schema_version": confirmation.schema_version,
                "parser_version": confirmation.parser_version,
                "plan_validator_revision": confirmation.validator_revision,
                "sheet_name": confirmation.sheet_name,
                "scope": confirmation.scope,
                "row_count": len(parsed.row_ledger),
                "row_roles": role_counts,
                "event_count": len(parsed.events),
                "row_ledger_sha256": parsed.row_ledger_sha256,
                "import_request": {
                    "preview_id": preview_id,
                    "sheet_name": pending.detected["sheet_name"],
                    "header_row": pending.detected["header_row"],
                    "group_header_row": pending.detected.get("group_header_row"),
                    "event_header_row": pending.detected["event_header_row"],
                    "layout_type": pending.detected["layout_type"],
                    "field_mapping": pending.detected["field_mapping"],
                    "group_field_mapping": pending.detected["group_field_mapping"],
                    "event_field_mapping": pending.detected["event_field_mapping"],
                    "item_name_parse_strategy": pending.detected["item_name_parse_strategy"],
                    "structure_source_sha256": confirmation.source_sha256,
                    "structure_plan_sha256": confirmation.plan_sha256,
                },
                "preview": self._preview_payload(pending, parsed),
                "snapshot_activation_allowed": False,
            }
        finally:
            pending.analysis_lock.release()

    async def analyze_preview(self, preview_id: str, request: PreviewMappingRequest, *, owner_key: str | None = None) -> dict:
        with self._lock:
            self._prune_previews()
            record = self._pending.get(preview_id)
        if record is None or record.owner_key != owner_key:
            raise OneCImportError("Предпросмотр истёк или уже использован. Загрузите файл повторно.")
        acquired = await asyncio.to_thread(record.analysis_lock.acquire)
        try:
            if record.structure_plan_candidate is not None or record.structure_confirmation is not None:
                raise OneCImportError(
                    "План интерпретации уже передан на проверку. Для изменения структуры начните предпросмотр заново."
                )
            structure = await asyncio.to_thread(
                inspect_sheet_mapping,
                record.path,
                request.sheet_name,
                group_header_row=request.group_header_row,
                event_header_row=request.event_header_row or request.header_row,
            )
            header_row = structure["header_row"]
            headers = structure["headers"]
            if len(headers) > 100:
                raise OneCImportError("В листе XLSX слишком много столбцов.")
            mapping = {field: request.field_mapping.get(field) for field in FIELD_NAMES}
            if request.layout_type == "hierarchical_grouped":
                group_headers = structure["group_headers"] or headers
                group_mapping_source = request.group_field_mapping or request.field_mapping
                event_mapping_source = request.event_field_mapping or request.field_mapping
                group_mapping = {field: group_mapping_source.get(field) for field in FIELD_NAMES}
                group_mapping["warehouse"] = None
                event_mapping = {field: event_mapping_source.get(field) for field in FIELD_NAMES}
                group_row = request.group_header_row or structure.get("group_header_row") or header_row
                event_row = request.event_header_row or header_row
            else:
                group_headers = []
                group_mapping = {field: None for field in FIELD_NAMES}
                event_mapping = mapping
                group_row = None
                event_row = header_row
            if any(index is not None and index >= len(headers) for index in event_mapping.values()):
                raise OneCImportError("Сопоставление содержит столбец вне заголовков.")
            if any(index is not None and index >= len(group_headers) for index in group_mapping.values()):
                raise OneCImportError("Сопоставление полей группы содержит столбец вне заголовков.")
            ambiguities = _active_header_ambiguities(
                request.layout_type,
                structure.get("ambiguous_header_fields", {"group": {}, "event": {}}),
            )
            for role, role_mapping in (("group", group_mapping), ("event", event_mapping)):
                for field, indexes in ambiguities.get(role, {}).items():
                    if role_mapping.get(field) not in indexes:
                        raise OneCImportError(
                            f"Повторный заголовок поля «{field}»: выберите один из столбцов вручную."
                        )
            group_signature = header_signature(group_headers) if group_headers else None
            event_signature = header_signature(headers)
            combined_signature = (
                hashlib.sha256(json.dumps([group_signature, event_signature], separators=(",", ":")).encode()).hexdigest()
                if group_row is not None and group_row != event_row
                else event_signature
            )
            detected = dict(record.detected)
            detected.update({
                "sheet_name": request.sheet_name,
                "header_row": header_row,
                "headers": headers,
                "group_header_row": group_row,
                "event_header_row": event_row,
                "group_headers": group_headers,
                "group_header_signature": group_signature,
                "event_header_signature": event_signature,
                "header_signature": combined_signature,
                "layout_type": request.layout_type,
                "field_mapping": event_mapping,
                "group_field_mapping": group_mapping,
                "event_field_mapping": event_mapping,
                "ambiguous_header_fields": structure.get("ambiguous_header_fields", {"group": {}, "event": {}}),
                "item_name_parse_strategy": request.item_name_parse_strategy,
                "warehouse_header_ambiguous": structure.get("warehouse_header_ambiguous", False),
            })
            if detected.get("warehouse_header_ambiguous") and event_mapping.get("warehouse") is None:
                raise OneCImportError("Выберите столбец «Склад» вручную: заголовок встречается несколько раз.")
            parsed = await asyncio.to_thread(
                parse_workbook,
                record.path,
                filename=record.filename,
                file_sha256=record.file_sha256,
                sheet_name=request.sheet_name,
                header_row=event_row,
                headers=headers,
                layout_type=request.layout_type,
                field_mapping=event_mapping,
                item_name_parse_strategy=request.item_name_parse_strategy,
                group_header_row=group_row,
                event_header_row=event_row,
                group_headers=group_headers,
                group_field_mapping=group_mapping,
                event_field_mapping=event_mapping,
                group_header_signature=group_signature,
                event_header_signature=event_signature,
                organization_currency=record.organization_currency,
            )
            record.detected = detected
            record.mapping_required = False
            record.profile_selection_required = False
            record.structure_plan_required = False
            record.analysis_key = self._analysis_key(detected)
            return self._preview_payload(record, parsed)
        finally:
            if acquired:
                record.analysis_lock.release()

    def _get_preview(self, preview_id: str, owner_key: str | None) -> _PendingPreview:
        with self._lock:
            self._prune_previews()
            record = self._pending.get(preview_id)
            if record is None or record.owner_key != owner_key:
                raise OneCImportError("Предпросмотр истёк или уже использован. Загрузите файл повторно.")
            if not record.analysis_lock.acquire(blocking=False):
                raise OneCHistoryActivityConflict(
                    "ONE_C_HISTORY_UPDATE_IN_PROGRESS",
                    "Этот предпросмотр уже обрабатывается. Повторите позже.",
                    active_sourcing_count=int(self.activity_registry.status()["active_sourcing_count"]),
                )
        return record

    def _extend_preview_ttl(self, preview_id: str, pending: _PendingPreview) -> None:
        with self._lock:
            if self._pending.get(preview_id) is pending:
                pending.expires_at = time.monotonic() + PREVIEW_TTL_SECONDS

    async def import_confirmed(
        self,
        request: ImportMappingRequest,
        *,
        owner_key: str | None = None,
        actor: dict[str, str | None] | None = None,
        can_manage_profiles: bool = True,
        can_import_history: bool = False,
    ) -> dict:
        if request.save_profile and not can_manage_profiles:
            raise PermissionError("Недостаточно прав для сохранения профиля импорта.")
        try:
            pending = self._get_preview(request.preview_id, owner_key)
        except OneCHistoryActivityConflict as exc:
            if actor:
                self.repository.record_attempt(exc.code, actor=actor)
            raise
        try:
            update_lease = self.activity_registry.try_begin_update()
        except OneCHistoryActivityConflict as exc:
            self._extend_preview_ttl(request.preview_id, pending)
            pending.analysis_lock.release()
            if actor:
                self.repository.record_attempt(exc.code, actor=actor)
            raise
        except Exception:
            pending.analysis_lock.release()
            raise
        file_sha256 = pending.file_sha256
        staging: Path | None = None
        committed = False
        terminal = False
        post_commit_warnings: list[str] = []
        try:
            detected = pending.detected
            structure_confirmation = pending.structure_confirmation
            if pending.structure_plan_required:
                if structure_confirmation is None or pending.structure_plan_candidate is None:
                    raise OneCImportError("Сначала требуется проверить и подтвердить план структурной интерпретации.")
                actor_identity, _actor_user_id, _actor_username, actor_role = self._authorized_actor(
                    owner_key, actor, can_import_history,
                )
                if (
                    actor_identity != structure_confirmation.actor_identity
                    or actor_role != structure_confirmation.actor_role
                    or structure_confirmation.operation_id != request.preview_id
                    or structure_confirmation.source_sha256 != pending.file_sha256
                    or request.structure_source_sha256 != structure_confirmation.source_sha256
                    or request.structure_plan_sha256 != structure_confirmation.plan_sha256
                    or structure_confirmation.schema_version != PLAN_SCHEMA_VERSION
                    or structure_confirmation.parser_version != PARSER_VERSION
                    or structure_confirmation.validator_revision != PLAN_VALIDATOR_REVISION
                    or structure_confirmation.scope != "selected_sheet_all_rows"
                    or request.save_profile
                    or request.profile_id is not None
                ):
                    raise OneCImportError("Авторизованное подтверждение структуры устарело или не совпадает с импортом.")
                if pending.base_detected.get("sheet_names") != [structure_confirmation.sheet_name]:
                    raise OneCImportError("Нельзя заменить историю импортом только одного листа многолистовой книги.")
            elif request.structure_source_sha256 is not None or request.structure_plan_sha256 is not None:
                raise OneCImportError("Подтверждение структуры не найдено для этого предпросмотра.")
            legacy_mapping = {field: request.field_mapping.get(field) for field in FIELD_NAMES}
            has_role_mappings = bool(request.group_field_mapping or request.event_field_mapping)
            if has_role_mappings:
                group_mapping = {field: request.group_field_mapping.get(field) for field in FIELD_NAMES}
                event_mapping = {field: request.event_field_mapping.get(field) for field in FIELD_NAMES}
            elif legacy_mapping == detected.get("field_mapping"):
                group_mapping = dict(detected.get("group_field_mapping", {}))
                event_mapping = dict(detected.get("event_field_mapping", detected["field_mapping"]))
            else:
                group_mapping = dict(legacy_mapping)
                event_mapping = dict(legacy_mapping)
            if request.layout_type == "hierarchical_grouped":
                group_mapping["warehouse"] = None
            group_row = request.group_header_row if request.group_header_row is not None else detected.get("group_header_row")
            event_row = request.event_header_row if request.event_header_row is not None else detected.get("event_header_row", detected["header_row"])
            mapping = event_mapping
            if request.sheet_name not in (None, detected["sheet_name"]) or request.header_row not in (None, detected["header_row"]):
                raise OneCImportError("Сначала обновите предпросмотр для выбранного листа и строки заголовков.")
            if group_row != detected.get("group_header_row") or event_row != detected.get("event_header_row", detected["header_row"]):
                raise OneCImportError("Сначала обновите предпросмотр для выбранных строк заголовков.")
            requested_config = dict(detected)
            requested_config.update({
                "layout_type": request.layout_type,
                "field_mapping": mapping,
                "group_field_mapping": group_mapping,
                "event_field_mapping": event_mapping,
                "group_header_row": group_row,
                "event_header_row": event_row,
                "item_name_parse_strategy": request.item_name_parse_strategy,
            })
            if pending.mapping_required or pending.analysis_key != self._analysis_key(requested_config):
                raise OneCImportError("Сначала обновите предпросмотр для выбранного сопоставления.")
            if any(index is not None and index >= len(detected["headers"]) for index in event_mapping.values()):
                raise OneCImportError("Сопоставление содержит столбец вне заголовков.")
            if detected.get("warehouse_header_ambiguous") and event_mapping.get("warehouse") is None:
                raise OneCImportError("Выберите столбец «Склад» вручную: заголовок встречается несколько раз.")
            if any(index is not None and index >= len(detected.get("group_headers", detected["headers"])) for index in group_mapping.values()):
                raise OneCImportError("Сопоставление полей группы содержит столбец вне заголовков.")
            ambiguities = _active_header_ambiguities(
                request.layout_type,
                detected.get("ambiguous_header_fields", {"group": {}, "event": {}}),
            )
            for role, role_mapping in (("group", group_mapping), ("event", event_mapping)):
                for field, indexes in ambiguities.get(role, {}).items():
                    if role_mapping.get(field) not in indexes:
                        raise OneCImportError(
                            f"Повторный заголовок поля «{field}»: выберите один из столбцов вручную."
                        )
            profile_id = request.profile_id if request.save_profile else (
                pending.profile_id if pending.profile_mapping_key == pending.analysis_key else None
            )
            profile_revision = pending.profile_revision if profile_id == pending.profile_id else None
            if request.save_profile:
                profile_name = (request.profile_name or "").strip()
                if not profile_name and profile_id:
                    profile_name = (self.repository.profile(profile_id) or ImportProfile(
                        profile_id=uuid.uuid4().hex, name="Импорт 1С", layout_type=request.layout_type,
                        sheet_name=detected["sheet_name"], header_row=detected["header_row"],
                        field_mapping={key: value for key, value in mapping.items() if value is not None},
                        group_header_row=group_row, event_header_row=event_row,
                        group_field_mapping={key: value for key, value in group_mapping.items() if value is not None},
                        event_field_mapping={key: value for key, value in event_mapping.items() if value is not None},
                        item_name_parse_strategy=request.item_name_parse_strategy,
                        header_signature=detected["header_signature"], parser_version=PARSER_VERSION,
                    )).name
                if not profile_name:
                    raise OneCImportError("Укажите название профиля сопоставления.")
                if profile_id and self.repository.profile(profile_id) is None:
                    raise OneCImportError("Профиль для обновления не найден.")
                profile = ImportProfile(
                    profile_id=profile_id or uuid.uuid4().hex,
                    name=profile_name,
                    layout_type=request.layout_type,
                    sheet_name=detected["sheet_name"],
                    header_row=detected["header_row"],
                    field_mapping={key: value for key, value in mapping.items() if value is not None},
                    group_header_row=group_row,
                    event_header_row=event_row,
                    group_field_mapping={key: value for key, value in group_mapping.items() if value is not None},
                    event_field_mapping={key: value for key, value in event_mapping.items() if value is not None},
                    item_name_parse_strategy=request.item_name_parse_strategy,
                    header_signature=detected["header_signature"],
                    parser_version=PARSER_VERSION,
                )
                profile = self.repository.save_profile(profile)
                profile_id = profile.profile_id
                profile_revision = profile.revision

            parsed: ParsedWorkbook = await asyncio.to_thread(
                reparse_confirmed_interpretation_plan,
                pending.path,
                pending.structure_plan_candidate,
                expected_source_sha256=structure_confirmation.source_sha256,
                expected_plan_sha256=structure_confirmation.plan_sha256,
                filename=pending.filename,
                organization_currency=pending.organization_currency,
            ) if structure_confirmation is not None else (
                await asyncio.to_thread(
                    parse_workbook,
                    pending.path,
                    filename=pending.filename,
                    file_sha256=file_sha256,
                    sheet_name=detected["sheet_name"],
                    header_row=event_row or detected["header_row"],
                    headers=detected["headers"],
                    layout_type=request.layout_type,
                    field_mapping=mapping,
                    item_name_parse_strategy=request.item_name_parse_strategy,
                    group_header_row=group_row,
                    event_header_row=event_row,
                    group_headers=detected.get("group_headers", []),
                    group_field_mapping=group_mapping,
                    event_field_mapping=event_mapping,
                    group_header_signature=detected.get("group_header_signature"),
                    event_header_signature=detected.get("event_header_signature"),
                    organization_currency=pending.organization_currency,
                )
            )
            if structure_confirmation is not None:
                plan_inspection, structured_parsed = parsed
                if (
                    plan_inspection.get("status") != "candidate_verified_for_human_confirmation"
                    or structured_parsed is None
                ):
                    reasons = plan_inspection.get("reasons") or ["План структуры не прошёл повторную проверку."]
                    raise OneCImportError(" ".join(str(reason) for reason in reasons))
                parsed = structured_parsed
            semantic_import_fingerprint = self._semantic_import_fingerprint(requested_config, parsed.events)
            active = self.repository.active_metadata()
            if (
                active
                and active.get("sha256") == file_sha256
                and active.get("semantic_import_fingerprint") == semantic_import_fingerprint
                and self.repository.has_valid_original_source(active)
                and self.repository.has_valid_row_ledger(active)
            ):
                self.repository.record_attempt(
                    "already_active", file_sha256=file_sha256, warning_count=len(parsed.warnings),
                    actor=actor, resulting_catalog_version=self.repository.catalog_version(),
                )
                terminal = True
                return {
                    "status": "already_active",
                    "idempotent": True,
                    "active_import": active,
                    "profile_id": profile_id,
                }

            with self._import_lock:
                self.repository.record_attempt("building", file_sha256=file_sha256)
                original_source = await asyncio.to_thread(
                    self.repository.persist_original_source,
                    pending.path,
                    expected_sha256=file_sha256,
                    expected_size_bytes=pending.file_size_bytes,
                )
                provenance_body = {
                    "profile_id": profile_id,
                    "profile_revision": profile_revision,
                    "layout_type": request.layout_type,
                    "group_header_row": group_row,
                    "event_header_row": event_row,
                    "group_field_mapping": group_mapping,
                    "event_field_mapping": event_mapping,
                    "field_mapping": mapping,
                    "item_name_parse_strategy": request.item_name_parse_strategy,
                    "group_header_signature": detected.get("group_header_signature"),
                    "event_header_signature": detected.get("event_header_signature"),
                    "header_signature": detected["header_signature"],
                    "parser_version": PARSER_VERSION,
                }
                if structure_confirmation is not None:
                    provenance_body["structure_plan_confirmation"] = {
                        "format_version": pending.structure_plan_candidate["format_version"],
                        "plan": pending.structure_plan_candidate,
                        "operation_id": structure_confirmation.operation_id,
                        "authorized_subject": {
                            "user_id": structure_confirmation.actor_user_id,
                            "username": structure_confirmation.actor_username,
                            "role": structure_confirmation.actor_role,
                        },
                        "permission": structure_confirmation.capability,
                        "confirmed_at": structure_confirmation.confirmed_at,
                        "source_sha256": structure_confirmation.source_sha256,
                        "plan_sha256": structure_confirmation.plan_sha256,
                        "schema_version": structure_confirmation.schema_version,
                        "parser_version": structure_confirmation.parser_version,
                        "validator_revision": structure_confirmation.validator_revision,
                        "sheet_name": structure_confirmation.sheet_name,
                        "scope": structure_confirmation.scope,
                    }
                provenance = {
                    **provenance_body,
                    "fingerprint": hashlib.sha256(json.dumps(
                        provenance_body, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")).hexdigest(),
                }
                staging = await asyncio.to_thread(
                    self.repository.build_staging_snapshot, parsed,
                    profile_id=profile_id, mapping_provenance=provenance,
                    semantic_import_fingerprint=semantic_import_fingerprint,
                    original_source=original_source,
                )
                try:
                    # Defer the provider import to avoid the sourcing/package-init cycle.
                    from averon_import.services.sourcing.providers.one_c_history import OneCHistoryProvider

                    activation_warnings = await asyncio.to_thread(
                        self.repository.activate,
                        staging,
                        validate_snapshot=OneCHistoryProvider._build_projection,
                        require_original_source=True,
                        require_row_ledger=True,
                    )
                except OneCHistoryReadError as exc:
                    raise OneCImportError(str(exc)) from exc
                post_commit_warnings.extend(activation_warnings)
                committed = True
                staging = None
            try:
                self.repository.record_attempt(
                    "succeeded", file_sha256=file_sha256, warning_count=len(parsed.warnings),
                    actor=actor, resulting_catalog_version=self.repository.catalog_version(),
                )
            except Exception:
                post_commit_warnings.append("Снимок активирован, но статус попытки импорта не удалось обновить.")
            try:
                active_metadata = self.repository.active_metadata()
            except Exception:
                active_metadata = None
                post_commit_warnings.append("Снимок активирован, но его статус не удалось прочитать.")
            terminal = True
            return {
                "status": "succeeded",
                "idempotent": False,
                "active_import": active_metadata,
                "profile_id": profile_id,
                "warnings": post_commit_warnings,
            }
        except OneCImportError as exc:
            terminal = True
            if committed:
                try:
                    active_metadata = self.repository.active_metadata()
                except Exception:
                    active_metadata = None
                try:
                    self.repository.record_attempt(
                        "succeeded_with_warning", file_sha256=file_sha256,
                        warning_count=len(parsed.warnings), actor=actor,
                        resulting_catalog_version=self.repository.catalog_version(),
                    )
                except Exception:
                    pass
                return {
                    "status": "succeeded", "idempotent": False,
                    "active_import": active_metadata, "profile_id": pending.profile_id,
                    "warnings": [*post_commit_warnings, "Снимок активирован; завершение служебного учёта потребовало проверки."],
                }
            try:
                self.repository.record_attempt(
                    "failed", file_sha256=file_sha256, error_code="IMPORT_VALIDATION_FAILED", actor=actor,
                )
            except Exception:
                pass
            raise
        except Exception as exc:
            terminal = True
            if committed:
                try:
                    active_metadata = self.repository.active_metadata()
                except Exception:
                    active_metadata = None
                try:
                    self.repository.record_attempt(
                        "succeeded_with_warning", file_sha256=file_sha256,
                        warning_count=len(parsed.warnings), actor=actor,
                        resulting_catalog_version=self.repository.catalog_version(),
                    )
                except Exception:
                    pass
                return {
                    "status": "succeeded", "idempotent": False, "active_import": active_metadata,
                    "profile_id": pending.profile_id,
                    "warnings": [*post_commit_warnings, "Снимок активирован; служебное обновление после фиксации завершилось с ошибкой."],
                }
            try:
                self.repository.record_attempt("failed", file_sha256=file_sha256, error_code="IMPORT_FAILED", actor=actor)
            except Exception:
                pass
            raise OneCImportError("Не удалось активировать историю закупок. Текущий снимок не изменён.") from exc
        finally:
            if terminal:
                with self._lock:
                    if self._pending.get(request.preview_id) is pending:
                        self._pending.pop(request.preview_id, None)
                try:
                    pending.path.unlink(missing_ok=True)
                except OSError:
                    pass
            if staging is not None:
                try:
                    staging.unlink(missing_ok=True)
                except OSError:
                    pass
            pending.analysis_lock.release()
            update_lease.release()


__all__ = ["OneCHistoryImportService"]
