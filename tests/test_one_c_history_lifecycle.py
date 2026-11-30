from __future__ import annotations

import asyncio
from datetime import datetime
import hashlib
import io
import json
from pathlib import Path

import pytest
from fastapi import HTTPException, UploadFile
from openpyxl import Workbook

from averon_import.services.auth import CurrentUser, Role
from averon_import.services.one_c_history.activity import OneCHistoryActivityConflict, OneCHistoryActivityRegistry
from averon_import.services.one_c_history.repository import OneCHistoryRepository
from averon_import.services.one_c_history.service import OneCHistoryImportService
from averon_import.services.one_c_history.models import (
    ImportMappingRequest,
    StructurePlanCandidateRequest,
    StructurePlanConfirmationRequest,
)
from averon_import.services.sourcing.models import ProductIntent
from averon_import.services.sourcing.providers.one_c_history import (
    HistoryMatchOutcome,
    OneCHistoryProvider,
)
from averon_import.services.one_c_history.structure_plan import (
    PLAN_FORMAT_VERSION,
    PLAN_ROLE_RULES,
    PLAN_SCHEMA_VERSION,
)
from averon_import.services.one_c_history.xlsx_import import OneCImportError, PARSER_VERSION


ACTOR = {"user_id": "p44-user-1", "username": "reviewer", "role": "user"}
OWNER_KEY = "id:p44-user-1"


def _workbook(path: Path, *, second_sheet: bool = False, neutral_price: bool = False) -> bytes:
    workbook = Workbook()
    workbook.properties.title = path.stem
    first = workbook.active
    first.title = "TDSheet"
    headers_a = [
        "Code A", "Material A", "Ед. изм.", "Количество", "Цена" if neutral_price else "Цена с НДС", "Сумма" if neutral_price else "Сумма с НДС",
        "Дата документа", "Тип документа", "Документ прихода", "Контрагент", "Валюта", "Ссылка на документ", "Номер строки", "Артикул номенклатуры",
    ]
    row_a = [
        "LIFE-A", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
        "Поступление товаров и услуг", "Поступление №A", "Поставщик A", "RUB", "DOC-STABLE-A", 1, "ART-LIFE-A",
    ]
    first.append(headers_a)
    first.append(row_a)
    headers_b = [
        "Валюта", "Документ прихода", "Контрагент", "Сумма" if neutral_price else "Сумма с НДС", "Цена" if neutral_price else "Цена с НДС", "Количество",
        "Ед. изм.", "Material B", "Код номенклатуры", "Тип документа", "Дата документа", "Ссылка на документ", "Номер строки", "Артикул номенклатуры",
    ]
    row_b = [
        "RUB", "Поступление №B", "Поставщик B", 36, 12, 3, "шт", "Штуцер B", "LIFE-B",
        "Поступление товаров и услуг", datetime(2026, 8, 2), "DOC-STABLE-B", 1, "ART-LIFE-B",
    ]
    first.append(headers_b)
    first.append(row_b)
    if second_sheet:
        workbook.create_sheet("Notes").append(["Workbook contains another sheet"])
    workbook.save(path)
    workbook.close()
    return path.read_bytes()


def _known_flat_workbook(path: Path) -> bytes:
    workbook = Workbook()
    workbook.properties.title = path.stem
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append([
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС", "Сумма с НДС",
        "Дата документа", "Тип документа", "Документ прихода", "Контрагент", "Валюта",
        "Ссылка на документ", "Номер строки", "Артикул",
    ])
    sheet.append([
        "KNOWN-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
        "Поступление товаров и услуг", "Поступление №known", "Поставщик", "RUB",
        "DOC-KNOWN", 1, "ART-KNOWN",
    ])
    workbook.save(path)
    workbook.close()
    return path.read_bytes()


def _plan(source: bytes, *, neutral_price: bool = False) -> dict:
    headers_a = [
        "Code A", "Material A", "Ед. изм.", "Количество", "Цена" if neutral_price else "Цена с НДС", "Сумма" if neutral_price else "Сумма с НДС",
        "Дата документа", "Тип документа", "Документ прихода", "Контрагент", "Валюта", "Ссылка на документ", "Номер строки", "Артикул номенклатуры",
    ]
    headers_b = [
        "Валюта", "Документ прихода", "Контрагент", "Сумма" if neutral_price else "Сумма с НДС", "Цена" if neutral_price else "Цена с НДС", "Количество",
        "Ед. изм.", "Material B", "Код номенклатуры", "Тип документа", "Дата документа", "Ссылка на документ", "Номер строки", "Артикул номенклатуры",
    ]
    fields_a = [
        "item_code", "item_name", "unit", "quantity", "reported_unit_price_gross", "amount_gross",
        "document_date", "document_type", "document_reference", "counterparty", "currency",
        "document_stable_reference", "document_line_number", "article",
    ]
    fields_b = [
        "currency", "document_reference", "counterparty", "amount_gross", "reported_unit_price_gross",
        "quantity", "unit", "item_name", "item_code", "document_type", "document_date",
        "document_stable_reference", "document_line_number", "article",
    ]

    def region(region_id: str, row: int, headers: list[str], fields: list[str]) -> dict:
        return {
            "region_id": region_id,
            "start_row": row,
            "end_row": row + 1,
            "start_column": 1,
            "end_column": len(headers),
            "layout_type": "flat",
            "group_header_rows": [],
            "event_header_rows": [row],
            "group_field_mappings": [],
            "event_field_mappings": [
                {"field": field, "column_index": column, "evidence_cell_refs": [f"{chr(64 + column)}{row}"]}
                for column, field in enumerate(fields, start=1)
            ],
        }

    return {
        "format_version": PLAN_FORMAT_VERSION,
        "schema_version": PLAN_SCHEMA_VERSION,
        "source_sha256": hashlib.sha256(source).hexdigest(),
        "parser_version": PARSER_VERSION,
        "sheet_name": "TDSheet",
        "scope": "selected_sheet_all_rows",
        "role_rules": list(PLAN_ROLE_RULES),
        "regions": [
            region("first-section", 1, headers_a, fields_a),
            region("reordered-section", 3, headers_b, fields_b),
        ],
    }


@pytest.fixture
def api(tmp_path, monkeypatch):
    from averon_import import main

    repository = OneCHistoryRepository(tmp_path / "data")
    service = OneCHistoryImportService(repository, activity_registry=OneCHistoryActivityRegistry())
    service.temp_root = tmp_path / "temp"
    service.temp_root.mkdir()
    current = {"user": CurrentUser(username="reviewer", role=Role.USER, user_id="p44-user-1")}
    monkeypatch.setattr(main, "one_c_history_service", service)
    yield main, service, current


def _upload(main, source: bytes) -> dict:
    return asyncio.run(main.create_one_c_history_preview(
        file=UploadFile(filename="unfamiliar.xlsx", file=io.BytesIO(source)),
        profile_id=None,
        user=main._p44_test_user,
    ))


def _inspect(main, preview: dict, source: bytes) -> dict:
    return asyncio.run(main.inspect_one_c_history_structure_plan(
        preview_id=preview["preview_id"],
        request=StructurePlanCandidateRequest(candidate=_plan(source)),
        user=main._p44_test_user,
    ))


def _confirm_plan(main, preview: dict, source: bytes, *, neutral_price: bool = False) -> dict:
    inspected = asyncio.run(main.inspect_one_c_history_structure_plan(
        preview_id=preview["preview_id"],
        request=StructurePlanCandidateRequest(candidate=_plan(source, neutral_price=neutral_price)),
        user=main._p44_test_user,
    ))
    assert inspected["status"] == "candidate_verified_for_human_confirmation"
    assert inspected["human_confirmation_required"] is True
    assert inspected["snapshot_activation_allowed"] is False
    assert inspected["full_workbook_scope_available"] is True
    result = asyncio.run(main.confirm_one_c_history_structure_plan(
        preview_id=preview["preview_id"],
        request=StructurePlanConfirmationRequest(
            source_sha256=inspected["source_sha256"],
            plan_sha256=inspected["plan_sha256"],
            confirmed=True,
        ),
        user=main._p44_test_user,
    ))
    assert result["status"] == "structure_confirmed_for_import_review"
    assert result["snapshot_activation_allowed"] is False
    assert result["event_count"] == 2
    return result


def _activate(main, confirmation: dict) -> dict:
    return asyncio.run(main.confirm_one_c_history_import(
        request=ImportMappingRequest.model_validate(confirmation["import_request"]),
        user=main._p44_test_user,
    ))


def test_known_flat_format_keeps_existing_import_path_and_safe_offer(api, tmp_path):
    main, service, current = api
    main._p44_test_user = current["user"]
    preview = _upload(main, _known_flat_workbook(tmp_path / "known.xlsx"))
    assert preview["structure_plan_required"] is False
    assert preview["mapping_required"] is False
    imported = asyncio.run(main.confirm_one_c_history_import(
        request=ImportMappingRequest(
            preview_id=preview["preview_id"],
            sheet_name=preview["sheet_name"],
            header_row=preview["header_row"],
            layout_type=preview["layout_type"],
            field_mapping=preview["field_mapping"],
            item_name_parse_strategy=preview["item_name_parse_strategy"],
        ),
        user=current["user"],
    ))
    assert imported["status"] == "succeeded"
    intent = ProductIntent(
        source_row_id="known-flat-lookup", source_text="Клапан М-500", normalized_name="Клапан М-500",
        article="ART-KNOWN", unit="шт", model="", required_attributes={}, search_queries=[],
    )
    lookup = OneCHistoryProvider(service.repository).lookup(intent)
    assert lookup.outcome is HistoryMatchOutcome.SAFE_MATCH
    assert lookup.selected_offer is not None and str(lookup.selected_offer.price) == "10"


def test_authenticated_structure_plan_lifecycle_activates_full_snapshot_and_projects_events(api, tmp_path, monkeypatch):
    main, service, current = api
    main._p44_test_user = current["user"]
    source = _workbook(tmp_path / "two-sections.xlsx")
    preview = _upload(main, source)
    assert preview["mapping_required"] is True
    confirmation = _confirm_plan(main, preview, source)

    projection_calls = []
    original_projection = OneCHistoryProvider._build_projection

    def projection(snapshot):
        projection_calls.append(snapshot.version)
        return original_projection(snapshot)

    monkeypatch.setattr(OneCHistoryProvider, "_build_projection", staticmethod(projection))
    activated = _activate(main, confirmation)
    assert activated["status"] == "succeeded"
    assert activated["active_import"]["original_filename"] == "unfamiliar.xlsx"
    assert projection_calls

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    events = sorted(
        ((item.display_name, event) for item in snapshot.items for event in item.events),
        key=lambda pair: pair[1].source_row,
    )
    assert [(event.source_row, item_name, event.effective_unit_price_gross) for item_name, event in events] == [
        (2, "Клапан М-500", 10), (4, "Штуцер B", 12),
    ]
    connection = service.repository._connect()
    try:
        ledger = [dict(row) for row in connection.execute("SELECT * FROM source_row_ledger ORDER BY source_row")]
    finally:
        connection.close()
    assert [row["source_row"] for row in ledger] == [1, 2, 3, 4]
    decoded = [json.loads(row["classification_basis_json"]) for row in ledger]
    assert decoded[0]["plan_region_id"] == "first-section"
    assert decoded[2]["plan_region_id"] == "reordered-section"
    assert decoded[1]["structure_plan_sha256"] == confirmation["plan_sha256"]

    provider = OneCHistoryProvider(service.repository)
    intent = ProductIntent(
        source_row_id="lifecycle-lookup", source_text="Клапан М-500", normalized_name="Клапан М-500",
        article="ART-LIFE-A", unit="шт", model="", required_attributes={}, search_queries=[],
    )
    lookup = provider.lookup(intent)
    assert lookup.outcome is HistoryMatchOutcome.SAFE_MATCH
    assert lookup.selected_offer is not None and str(lookup.selected_offer.price) == "10"


def test_structure_confirmation_is_bound_to_authenticated_actor_and_source(api, tmp_path):
    main, service, current = api
    main._p44_test_user = current["user"]
    source = _workbook(tmp_path / "actor-binding.xlsx")
    preview = _upload(main, source)
    confirmation = _confirm_plan(main, preview, source)
    old_snapshot = service.repository.active_metadata()
    assert old_snapshot is None

    current["user"] = CurrentUser(username="reviewer", role=Role.ADMIN, user_id="p44-user-1")
    main._p44_test_user = current["user"]
    with pytest.raises(HTTPException) as error:
        _activate(main, confirmation)
    assert error.value.status_code == 400
    assert service.repository.active_metadata() is None


def test_structure_candidate_sha_mismatch_is_rejected_before_confirmation(api, tmp_path):
    main, service, current = api
    main._p44_test_user = current["user"]
    source = _workbook(tmp_path / "source-mismatch.xlsx")
    preview = _upload(main, source)
    candidate = _plan(source)
    candidate["source_sha256"] = "0" * 64
    response = asyncio.run(main.inspect_one_c_history_structure_plan(
        preview_id=preview["preview_id"],
        request=StructurePlanCandidateRequest(candidate=candidate),
        user=current["user"],
    ))
    assert response["status"] == "rejected"
    assert service.repository.active_metadata() is None


def test_multisheet_scope_cannot_activate_selected_sheet_only_and_preserves_snapshot(api, tmp_path):
    main, service, current = api
    main._p44_test_user = current["user"]
    baseline = _workbook(tmp_path / "base.xlsx")
    preview = _upload(main, baseline)
    confirmation = _confirm_plan(main, preview, baseline)
    activated = _activate(main, confirmation)
    assert activated["status"] == "succeeded"
    previous = service.repository.active_metadata()
    assert previous is not None

    multi_sheet = _workbook(tmp_path / "multi.xlsx", second_sheet=True)
    second_preview = _upload(main, multi_sheet)
    candidate = _inspect(main, second_preview, multi_sheet)
    assert candidate["full_workbook_scope_available"] is False
    with pytest.raises(HTTPException) as error:
        asyncio.run(main.confirm_one_c_history_structure_plan(
            preview_id=second_preview["preview_id"],
            request=StructurePlanConfirmationRequest(
                source_sha256=candidate["source_sha256"],
                plan_sha256=candidate["plan_sha256"],
                confirmed=True,
            ),
            user=current["user"],
        ))
    assert error.value.status_code == 400
    assert service.repository.active_metadata()["sha256"] == previous["sha256"]


def test_review_price_basis_remains_unusable_after_structural_confirmation(api, tmp_path):
    main, service, current = api
    main._p44_test_user = current["user"]
    source = _workbook(tmp_path / "unknown-tax.xlsx", neutral_price=True)
    preview = _upload(main, source)
    confirmation = _confirm_plan(main, preview, source, neutral_price=True)
    imported = _activate(main, confirmation)
    assert imported["status"] == "succeeded"

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    assert all(
        event.tax_basis_status != "confirmed"
        for item in snapshot.items for event in item.events
    )
    intent = ProductIntent(
        source_row_id="unknown-tax-lifecycle", source_text="Клапан М-500", normalized_name="Клапан М-500",
        article="LIFE-A", unit="шт", model="", required_attributes={}, search_queries=[],
    )
    result = OneCHistoryProvider(service.repository).lookup(intent)
    assert result.outcome is HistoryMatchOutcome.REVIEW
    assert result.selected_offer is None


def test_source_change_after_confirmation_is_rejected_without_activation(api, tmp_path):
    main, service, current = api
    main._p44_test_user = current["user"]
    source = _workbook(tmp_path / "changed-after-review.xlsx")
    preview = _upload(main, source)
    confirmation = _confirm_plan(main, preview, source)
    pending = service._pending[preview["preview_id"]]
    pending.path.write_bytes(source + b"tampered")

    with pytest.raises(HTTPException) as error:
        _activate(main, confirmation)
    assert error.value.status_code == 400
    assert service.repository.active_metadata() is None


def test_projection_failure_keeps_previous_snapshot_active(api, tmp_path, monkeypatch):
    main, service, current = api
    main._p44_test_user = current["user"]
    baseline = _workbook(tmp_path / "previous.xlsx")
    baseline_preview = _upload(main, baseline)
    baseline_confirmation = _confirm_plan(main, baseline_preview, baseline)
    assert _activate(main, baseline_confirmation)["status"] == "succeeded"
    previous = service.repository.active_metadata()
    previous_version = service.repository.catalog_version()
    assert previous is not None

    candidate_bytes = _workbook(tmp_path / "next.xlsx")
    candidate_preview = _upload(main, candidate_bytes)
    candidate_confirmation = _confirm_plan(main, candidate_preview, candidate_bytes)

    def broken_projection(_snapshot):
        from averon_import.services.one_c_history.read_model import OneCHistoryReadError

        raise OneCHistoryReadError("projection regression")

    monkeypatch.setattr(OneCHistoryProvider, "_build_projection", staticmethod(broken_projection))
    with pytest.raises(HTTPException) as error:
        _activate(main, candidate_confirmation)
    assert error.value.status_code == 400
    assert service.repository.active_metadata()["sha256"] == previous["sha256"]
    assert service.repository.read_catalog_snapshot().version == previous_version


def test_same_confirmed_workbook_is_idempotent_on_reimport(api, tmp_path):
    main, service, current = api
    main._p44_test_user = current["user"]
    source = _workbook(tmp_path / "repeat.xlsx")
    first_preview = _upload(main, source)
    first_confirmation = _confirm_plan(main, first_preview, source)
    first = _activate(main, first_confirmation)
    assert first["status"] == "succeeded"
    first_catalog_version = service.repository.catalog_version()

    second_preview = _upload(main, source)
    second_confirmation = _confirm_plan(main, second_preview, source)
    second = _activate(main, second_confirmation)
    assert second["status"] == "already_active"
    assert second["idempotent"] is True
    assert service.repository.catalog_version() == first_catalog_version


def test_concurrent_imports_of_one_confirmation_activate_at_most_once(api, tmp_path):
    main, service, current = api
    main._p44_test_user = current["user"]
    source = _workbook(tmp_path / "concurrent.xlsx")
    preview = _upload(main, source)
    confirmation = _confirm_plan(main, preview, source)
    request = ImportMappingRequest.model_validate(confirmation["import_request"])

    async def concurrent_calls():
        return await asyncio.gather(
            main.confirm_one_c_history_import(request=request, user=current["user"]),
            main.confirm_one_c_history_import(request=request, user=current["user"]),
            return_exceptions=True,
        )

    results = asyncio.run(concurrent_calls())
    assert sum(isinstance(result, dict) and result.get("status") == "succeeded" for result in results) == 1
    errors = [result for result in results if isinstance(result, HTTPException)]
    assert len(errors) == 1 and errors[0].status_code == 409
    assert service.repository.active_metadata() is not None


def test_candidate_review_requires_import_capability(api, tmp_path):
    main, service, current = api
    main._p44_test_user = current["user"]
    source = _workbook(tmp_path / "permission.xlsx")
    preview = _upload(main, source)
    pending = service._pending[preview["preview_id"]]

    async def attempt_without_capability():
        return await service.inspect_structure_plan_candidate(
            preview["preview_id"],
            StructurePlanCandidateRequest(candidate=_plan(source)),
            owner_key=OWNER_KEY,
            actor=ACTOR,
            can_import_history=False,
        )

    with pytest.raises(PermissionError):
        asyncio.run(attempt_without_capability())
    assert pending.structure_confirmation is None
    assert service.repository.active_metadata() is None


def test_structure_confirmation_rejects_foreign_forged_revoked_and_failed_staging_paths(api, tmp_path, monkeypatch):
    main, service, current = api
    main._p44_test_user = current["user"]
    baseline = _known_flat_workbook(tmp_path / "baseline.xlsx")
    baseline_preview = _upload(main, baseline)
    assert asyncio.run(main.confirm_one_c_history_import(
        request=ImportMappingRequest(
            preview_id=baseline_preview["preview_id"], sheet_name=baseline_preview["sheet_name"],
            header_row=baseline_preview["header_row"], layout_type=baseline_preview["layout_type"],
            field_mapping=baseline_preview["field_mapping"],
            item_name_parse_strategy=baseline_preview["item_name_parse_strategy"],
        ), user=current["user"],
    ))["status"] == "succeeded"
    previous = service.repository.active_metadata()
    previous_version = service.repository.catalog_version()

    source = _workbook(tmp_path / "authorization.xlsx")
    preview = _upload(main, source)
    candidate = _inspect(main, preview, source)
    pending = service._pending[preview["preview_id"]]
    plan = _plan(source)
    replacement = json.loads(json.dumps(plan))
    replacement["regions"][0]["region_id"] = "replacement-section"
    assert pending.analysis_lock.acquire(blocking=False)
    try:
        with pytest.raises(OneCHistoryActivityConflict) as busy:
            asyncio.run(service.inspect_structure_plan_candidate(
                preview["preview_id"], StructurePlanCandidateRequest(candidate=replacement),
                owner_key=OWNER_KEY, actor=ACTOR, can_import_history=True,
            ))
        assert busy.value.code == "ONE_C_HISTORY_UPDATE_IN_PROGRESS"
        assert pending.structure_plan_sha256 == candidate["plan_sha256"]
    finally:
        pending.analysis_lock.release()

    with pytest.raises(HTTPException) as foreign:
        asyncio.run(main.confirm_one_c_history_structure_plan(
            preview_id=preview["preview_id"],
            request=StructurePlanConfirmationRequest(
                source_sha256=preview["sha256"], plan_sha256=candidate["plan_sha256"], confirmed=True,
            ),
            user=CurrentUser(username="other", role=Role.USER, user_id="other-user"),
        ))
    assert foreign.value.status_code == 400
    forged = ImportMappingRequest(
        preview_id=preview["preview_id"], layout_type="flat",
        structure_source_sha256=preview["sha256"],
        structure_plan_sha256=candidate["plan_sha256"],
    )
    with pytest.raises(HTTPException) as unconfirmed:
        asyncio.run(main.confirm_one_c_history_import(request=forged, user=current["user"]))
    assert unconfirmed.value.status_code == 400
    assert service.repository.active_metadata()["sha256"] == previous["sha256"]
    assert service.repository.catalog_version() == previous_version

    revoked_preview = _upload(main, source)
    confirmed = _confirm_plan(main, revoked_preview, source)
    with pytest.raises(OneCImportError):
        asyncio.run(service.import_confirmed(
            ImportMappingRequest.model_validate(confirmed["import_request"]),
            owner_key=OWNER_KEY, actor=ACTOR, can_import_history=False,
        ))
    assert service.repository.active_metadata()["sha256"] == previous["sha256"]
    assert service.repository.catalog_version() == previous_version

    failed_preview = _upload(main, source)
    failed_confirmation = _confirm_plan(main, failed_preview, source)
    monkeypatch.setattr(
        service.repository, "build_staging_snapshot",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("injected structure staging failure")),
    )
    with pytest.raises(HTTPException) as staging_error:
        _activate(main, failed_confirmation)
    assert staging_error.value.status_code == 400
    assert service.repository.active_metadata()["sha256"] == previous["sha256"]
    assert service.repository.catalog_version() == previous_version


def test_replacing_confirmed_candidate_invalidates_previous_confirmation(api, tmp_path):
    main, service, current = api
    main._p44_test_user = current["user"]
    source = _workbook(tmp_path / "plan-replacement.xlsx")
    preview = _upload(main, source)
    old_confirmation = _confirm_plan(main, preview, source)

    replacement = _plan(source)
    replacement["regions"][0]["region_id"] = "replacement-section"
    inspected = asyncio.run(main.inspect_one_c_history_structure_plan(
        preview_id=preview["preview_id"],
        request=StructurePlanCandidateRequest(candidate=replacement),
        user=current["user"],
    ))
    assert inspected["status"] == "candidate_verified_for_human_confirmation"
    assert inspected["plan_sha256"] != old_confirmation["plan_sha256"]
    assert service._pending[preview["preview_id"]].structure_confirmation is None

    with pytest.raises(HTTPException) as error:
        _activate(main, old_confirmation)
    assert error.value.status_code == 400
    assert service.repository.active_metadata() is None
