from __future__ import annotations

import asyncio
import io
from decimal import Decimal
from pathlib import Path

from fastapi import UploadFile
from openpyxl import Workbook

from averon_import.services.app_settings import AppSettingsService
from averon_import.services.one_c_history.models import ImportMappingRequest
from averon_import.services.one_c_history.repository import OneCHistoryRepository
from averon_import.services.one_c_history.service import OneCHistoryImportService
from averon_import.services.one_c_history.xlsx_import import classify_source_currency

OWNER = "id:currency-test"
ACTOR = {"user_id": "currency-test", "username": "currency-test", "role": "admin"}


def _workbook(path: Path, *, currency_header: str | None = None, currency_value: str | None = None) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС",
        "Сумма с НДС", "Дата документа", "Тип документа", "Документ прихода",
    ]
    row = ["ART-1", "Клапан М-500", "шт", 2, 126.96, 253.92, "2026-10-01", "Поступление товаров и услуг", "ПН-1"]
    if currency_header is not None:
        headers.append(currency_header)
        row.append(currency_value)
    sheet.append(headers)
    sheet.append(row)
    workbook.save(path)
    workbook.close()
    return path.read_bytes()


async def _preview_and_import(path: Path, source: bytes, service: OneCHistoryImportService) -> OneCHistoryImportService:
    preview = await service.create_preview(
        UploadFile(filename=path.name, file=io.BytesIO(source)), owner_key=OWNER,
    )
    assert preview["mapping_required"] is False
    result = await service.import_confirmed(
        ImportMappingRequest(
            preview_id=preview["preview_id"], sheet_name=preview["sheet_name"],
            header_row=preview["header_row"], layout_type=preview["layout_type"],
            field_mapping=preview["field_mapping"],
            item_name_parse_strategy=preview["item_name_parse_strategy"],
        ),
        owner_key=OWNER, actor=ACTOR, can_import_history=True,
    )
    assert result["status"] == "succeeded"
    return service


def _service(tmp_path: Path, currency: str | None) -> OneCHistoryImportService:
    service = OneCHistoryImportService(OneCHistoryRepository(tmp_path / "data"))
    service.temp_root = tmp_path / "temp"
    service.temp_root.mkdir(parents=True, exist_ok=True)
    service.organization_currency_provider = lambda: currency
    return service


def test_classify_currency_applies_organization_default_only_when_missing():
    missing = classify_source_currency({"currency": None}, organization_currency="RUB")
    assert missing["status"] == "confirmed"
    assert missing["code"] == "RUB"
    assert missing["basis"] == "company_default"
    assert missing["default_applied"] is True
    assert ("organization_setting", "", "RUB") in missing["evidence"]

    explicit = classify_source_currency({"currency": "EUR"}, organization_currency="RUB")
    assert explicit["status"] == "confirmed"
    assert explicit["code"] == "EUR"
    assert explicit["basis"] == "currency_column"
    assert explicit["default_applied"] is False

    invalid = classify_source_currency({"currency": "EURO"}, organization_currency="RUB")
    assert invalid["status"] == "uncertain"
    assert invalid["code"] == ""
    assert invalid["default_applied"] is False

    conflicting = classify_source_currency(
        {"currency": "USD", "group_currency": "RUB"}, organization_currency="RUB",
    )
    assert conflicting["status"] == "conflict"
    assert conflicting["code"] == ""
    assert conflicting["default_applied"] is False

    disabled = classify_source_currency({"currency": None}, organization_currency="")
    assert disabled["status"] == "missing"
    assert disabled["code"] == ""


def test_missing_currency_uses_organization_setting_and_keeps_source_price(tmp_path):
    source = _workbook(tmp_path / "no-currency.xlsx")
    service = _service(tmp_path, "RUB")
    asyncio.run(_preview_and_import(tmp_path / "no-currency.xlsx", source, service))
    snapshot = service.repository.read_catalog_snapshot()
    event = snapshot.items[0].events[0]
    assert event.currency_status == "confirmed"
    assert event.currency_code == "RUB"
    assert event.currency_basis == "company_default"
    assert event.currency_default_applied is True
    assert event.reported_unit_price_gross == Decimal("126.96")


def test_explicit_source_currency_is_never_replaced_by_organization_setting(tmp_path):
    source = _workbook(tmp_path / "usd.xlsx", currency_header="Валюта", currency_value="USD")
    service = _service(tmp_path, "RUB")
    asyncio.run(_preview_and_import(tmp_path / "usd.xlsx", source, service))
    event = service.repository.read_catalog_snapshot().items[0].events[0]
    assert event.currency_status == "confirmed"
    assert event.currency_code == "USD"
    assert event.currency_basis == "currency_column"
    assert event.currency_default_applied is False


def test_app_settings_expose_and_persist_organization_currency(tmp_path):
    service = AppSettingsService(tmp_path)
    assert service.settings.one_c_history.currency == "RUB"
    assert service.public()["one_c_history"]["currency"] == "RUB"
    service.update({"one_c_history": {"currency": "RUB"}})
    assert AppSettingsService(tmp_path).settings.one_c_history.currency == "RUB"
    service.update({"one_c_history": {"currency": ""}})
    assert AppSettingsService(tmp_path).settings.one_c_history.currency == ""


def test_organization_currency_makes_historical_candidate_commercially_confirmable(tmp_path):
    from averon_import.services.manual_tenders.history_fuzzy_eligibility import (
        human_history_candidate_hard_gate,
        human_history_identity_gate,
    )
    from averon_import.services.sourcing.models import ProductIntent
    from averon_import.services.sourcing.providers.one_c_history import OneCHistoryProvider

    source = _workbook(tmp_path / "no-currency-manual.xlsx")
    service = _service(tmp_path, "RUB")
    asyncio.run(_preview_and_import(tmp_path / "no-currency-manual.xlsx", source, service))
    snapshot = service.repository.read_catalog_snapshot()
    item = snapshot.items[0]
    event = item.events[0]
    provider = OneCHistoryProvider(service.repository)
    intent = ProductIntent(
        source_row_id="x", source_text=item.display_name, normalized_name=item.display_name,
        article=item.article or "", unit=item.raw_unit or "piece", model="",
        required_attributes={}, search_queries=[],
    )
    offer = provider.lookup(intent).candidates[0]
    offer_dict = {
        "offer_id": offer.offer_id, "provider": offer.provider, "source_item_id": offer.source_item_id,
        "title": offer.title, "article": offer.article, "manufacturer": offer.manufacturer,
        "brand": offer.brand, "currency": offer.currency, "price_unit": offer.price_unit,
        "retrieval_classification": offer.history_retrieval_classification.value,
        "history_characteristic": (offer.attributes or {}).get("characteristic", ""),
        "price": str(offer.price),
    }
    provenance = dict(offer.data_provenance)
    source_row = {
        "excel_row": event.source_row, "raw_unit": event.raw_unit, "article": item.article or "",
        "manufacturer": item.manufacturer or "", "model": "", "name": item.display_name,
    }
    route = {
        "source_mode": "one_c_only", "final_source_kind": "history_review",
        "history_outcome": "REVIEW", "history_safe_basis": None,
        "history_catalog_version": snapshot.version,
    }
    match = {"offer_id": offer.offer_id, "decision": "REVIEW", "conflicting_attributes": []}
    assert human_history_identity_gate(
        source_row, offer_dict, provenance, match, route,
        expected_snapshot_version=snapshot.version, physical_excel_row=event.source_row,
    ) is None
    assert human_history_candidate_hard_gate(
        source_row, offer_dict, provenance, match, route,
        expected_snapshot_version=snapshot.version, physical_excel_row=event.source_row,
    ) is None

def test_manual_identity_allows_non_rub_but_price_is_not_commercially_usable(tmp_path):
    from averon_import.services.manual_tenders.history_fuzzy_eligibility import (
        human_history_candidate_hard_gate,
        human_history_identity_gate,
    )
    from averon_import.services.sourcing.models import ProductIntent
    from averon_import.services.sourcing.providers.one_c_history import OneCHistoryProvider

    source = _workbook(tmp_path / "usd-manual.xlsx", currency_header="Currency", currency_value="USD")
    service = _service(tmp_path, "RUB")
    asyncio.run(_preview_and_import(tmp_path / "usd-manual.xlsx", source, service))
    snapshot = service.repository.read_catalog_snapshot()
    item = snapshot.items[0]
    event = item.events[0]
    offer = OneCHistoryProvider(service.repository).lookup(ProductIntent(
        source_row_id="x", source_text=item.display_name, normalized_name=item.display_name,
        article=item.article or "", unit=item.raw_unit or "piece", model="",
        required_attributes={}, search_queries=[],
    )).candidates[0]
    offer_dict = {
        "offer_id": offer.offer_id, "provider": offer.provider, "source_item_id": offer.source_item_id,
        "title": offer.title, "article": offer.article, "manufacturer": offer.manufacturer,
        "brand": offer.brand, "currency": offer.currency, "price_unit": offer.price_unit,
        "retrieval_classification": offer.history_retrieval_classification.value,
        "history_characteristic": (offer.attributes or {}).get("characteristic", ""),
        "price": str(offer.price),
    }
    provenance = dict(offer.data_provenance)
    source_row = {
        "excel_row": event.source_row, "raw_unit": event.raw_unit, "article": item.article or "",
        "manufacturer": item.manufacturer or "", "model": "", "name": item.display_name,
    }
    route = {
        "source_mode": "one_c_only", "final_source_kind": "history_review",
        "history_outcome": "REVIEW", "history_safe_basis": None,
        "history_catalog_version": snapshot.version,
    }
    match = {"offer_id": offer.offer_id, "decision": "REVIEW", "conflicting_attributes": []}
    assert human_history_identity_gate(
        source_row, offer_dict, provenance, match, route,
        expected_snapshot_version=snapshot.version, physical_excel_row=event.source_row,
    ) is None
    assert human_history_candidate_hard_gate(
        source_row, offer_dict, provenance, match, route,
        expected_snapshot_version=snapshot.version, physical_excel_row=event.source_row,
    ) == "HISTORY_CANDIDATE_CURRENCY_INVALID"

def test_preview_pins_effective_currency_for_the_whole_lifecycle(tmp_path):
    source = _workbook(tmp_path / "pinned.xlsx")
    service = _service(tmp_path, "RUB")
    setting = {"value": "RUB"}
    service.organization_currency_provider = lambda: setting["value"]
    preview = asyncio.run(service.create_preview(
        UploadFile(filename="pinned.xlsx", file=io.BytesIO(source)), owner_key=OWNER,
    ))
    assert preview["organization_currency"] == "RUB"
    setting["value"] = "USD"
    result = asyncio.run(service.import_confirmed(
        ImportMappingRequest(
            preview_id=preview["preview_id"], sheet_name=preview["sheet_name"],
            header_row=preview["header_row"], layout_type=preview["layout_type"],
            field_mapping=preview["field_mapping"],
            item_name_parse_strategy=preview["item_name_parse_strategy"],
        ),
        owner_key=OWNER, actor=ACTOR, can_import_history=True,
    ))
    assert result["status"] == "succeeded"
    event = service.repository.read_catalog_snapshot().items[0].events[0]
    assert event.currency_code == "RUB"
    assert event.currency_basis == "company_default"


def test_currency_setting_change_uses_a_new_preview_and_fingerprint(tmp_path):
    source = _workbook(tmp_path / "fingerprint.xlsx")
    setting = {"value": "RUB"}
    service = _service(tmp_path, "RUB")
    service.organization_currency_provider = lambda: setting["value"]

    first = asyncio.run(service.create_preview(
        UploadFile(filename="fingerprint.xlsx", file=io.BytesIO(source)), owner_key=OWNER,
    ))
    asyncio.run(service.import_confirmed(
        ImportMappingRequest(
            preview_id=first["preview_id"], sheet_name=first["sheet_name"],
            header_row=first["header_row"], layout_type=first["layout_type"],
            field_mapping=first["field_mapping"],
            item_name_parse_strategy=first["item_name_parse_strategy"],
        ),
        owner_key=OWNER, actor=ACTOR, can_import_history=True,
    ))
    rub_metadata = service.repository.active_metadata()
    rub_events = service.repository.read_catalog_snapshot().items[0].events[0]

    setting["value"] = "USD"
    second = asyncio.run(service.create_preview(
        UploadFile(filename="fingerprint.xlsx", file=io.BytesIO(source)), owner_key=OWNER,
    ))
    assert second["organization_currency"] == "USD"
    asyncio.run(service.import_confirmed(
        ImportMappingRequest(
            preview_id=second["preview_id"], sheet_name=second["sheet_name"],
            header_row=second["header_row"], layout_type=second["layout_type"],
            field_mapping=second["field_mapping"],
            item_name_parse_strategy=second["item_name_parse_strategy"],
        ),
        owner_key=OWNER, actor=ACTOR, can_import_history=True,
    ))
    usd_metadata = service.repository.active_metadata()
    usd_events = service.repository.read_catalog_snapshot().items[0].events[0]
    assert usd_events.currency_code == "USD"
    assert usd_events.currency_basis == "company_default"
    assert rub_metadata["semantic_import_fingerprint"] != usd_metadata["semantic_import_fingerprint"]
    assert rub_events.currency_code == "RUB"


def test_displayed_history_record_can_be_rematerialized_for_direct_manual_choice(tmp_path):
    from averon_import.services.sourcing.models import ProductIntent
    from averon_import.services.sourcing.providers.one_c_history import OneCHistoryProvider

    source = _workbook(tmp_path / "displayed.xlsx")
    service = _service(tmp_path, "RUB")
    asyncio.run(_preview_and_import(tmp_path / "displayed.xlsx", source, service))
    snapshot = service.repository.read_catalog_snapshot()
    item = snapshot.items[0]
    intent = ProductIntent(
        source_row_id="x", source_text=item.display_name, normalized_name=item.display_name,
        article=item.article or "", unit=item.raw_unit or "piece", model="",
        required_attributes={}, search_queries=[],
    )
    provider = OneCHistoryProvider(service.repository)
    result = provider.materialize_displayed_history(
        intent,
        history_item_id=item.item_id,
        title=item.display_name,
        article=item.article or "",
        manufacturer=item.manufacturer or "",
        characteristic="",
    )
    assert result is not None
    assert result["offer"].source_item_id == item.item_id
    assert result["integrity_valid"] is True
    assert provider.materialize_displayed_history(
        intent, history_item_id=item.item_id, title="Wrong title",
    ) is None


def test_disabling_currency_changes_fingerprint_and_does_not_reuse_default_snapshot(tmp_path):
    source = _workbook(tmp_path / "disable.xlsx")
    setting = {"value": "RUB"}
    service = _service(tmp_path, "RUB")
    service.organization_currency_provider = lambda: setting["value"]

    asyncio.run(_preview_and_import(tmp_path / "disable.xlsx", source, service))
    rub_metadata = service.repository.active_metadata()
    rub_event = service.repository.read_catalog_snapshot().items[0].events[0]
    assert rub_event.currency_code == "RUB"
    assert rub_event.currency_basis == "company_default"

    setting["value"] = ""
    preview = asyncio.run(service.create_preview(
        UploadFile(filename="disable.xlsx", file=io.BytesIO(source)), owner_key=OWNER,
    ))
    assert preview["organization_currency"] is None
    asyncio.run(service.import_confirmed(
        ImportMappingRequest(
            preview_id=preview["preview_id"], sheet_name=preview["sheet_name"],
            header_row=preview["header_row"], layout_type=preview["layout_type"],
            field_mapping=preview["field_mapping"],
            item_name_parse_strategy=preview["item_name_parse_strategy"],
        ),
        owner_key=OWNER, actor=ACTOR, can_import_history=True,
    ))
    disabled_metadata = service.repository.active_metadata()
    disabled_event = service.repository.read_catalog_snapshot().items[0].events[0]
    assert disabled_event.currency_code == ""
    assert disabled_event.currency_basis == "no_currency_evidence"
    assert disabled_event.currency_default_applied is False
    assert disabled_metadata["semantic_import_fingerprint"] != rub_metadata["semantic_import_fingerprint"]


def test_displayed_history_rematerialization_fails_closed_when_identity_is_ambiguous():
    from types import SimpleNamespace
    from averon_import.services.sourcing.models import ProductIntent
    from averon_import.services.sourcing.providers.one_c_history import OneCHistoryProvider

    item = SimpleNamespace(item_id="item-1", article="", manufacturer="", characteristic="")
    variants = [
        SimpleNamespace(variant=SimpleNamespace(
            item_name="Одинаковое имя", article="", manufacturer="", characteristic="", variant_id=f"v{index}",
        ))
        for index in (1, 2)
    ]
    indexed = SimpleNamespace(item=item, indexed_variants=variants)
    projection = SimpleNamespace(items=[indexed])
    provider = SimpleNamespace(_load_projection=lambda: projection)
    intent = ProductIntent(
        source_row_id="x", source_text="Одинаковое имя", normalized_name="Одинаковое имя",
        article="", unit="piece", model="", required_attributes={}, search_queries=[],
    )
    assert OneCHistoryProvider.materialize_displayed_history(
        provider, intent, history_item_id="item-1", title="Одинаковое имя",
    ) is None


def test_settings_api_model_accepts_organization_currency():
    from averon_import.main import OneCHistorySettingsUpdate, SettingsUpdate

    update = SettingsUpdate.model_validate({"one_c_history": {"currency": "USD"}})
    assert update.one_c_history is not None
    assert update.one_c_history.currency == "USD"
    assert OneCHistorySettingsUpdate.model_validate({"currency": ""}).currency == ""
