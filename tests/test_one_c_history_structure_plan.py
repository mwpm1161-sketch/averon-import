from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import hashlib
from pathlib import Path

from openpyxl import Workbook

from averon_import.services.one_c_history.xlsx_import import PARSER_VERSION
from averon_import.services.one_c_history.structure_plan import (
    PLAN_FORMAT_VERSION,
    PLAN_ROLE_RULES,
    PLAN_SCHEMA_VERSION,
    interpretation_plan_sha256,
    validate_interpretation_plan_candidate,
)
from scripts.one_c_history_qwen_suggestion import (
    inspect_workbook_interpretation_plan,
    recheck_confirmed_interpretation_plan,
)


def _column_name(column: int) -> str:
    result = ""
    while column:
        column, remainder = divmod(column - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _save_workbook(path: Path, rows: list[list[object]], *, merges: tuple[str, ...] = ()) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for row in rows:
        sheet.append(row)
    for merge in merges:
        sheet.merge_cells(merge)
    workbook.save(path)
    workbook.close()
    return path.read_bytes()


def _mapping(field: str, column: int, row: int) -> dict:
    return {
        "field": field,
        "column_index": column,
        "evidence_cell_refs": [f"{_column_name(column)}{row}"],
    }


def _flat_mappings(headers: list[str], row: int) -> list[dict]:
    column_by_header = {header: index for index, header in enumerate(headers, start=1)}
    fields = {
        "Код номенклатуры": "item_code",
        "Наименование": "item_name",
        "Ед. изм.": "unit",
        "Количество": "quantity",
        "Цена с НДС": "reported_unit_price_gross",
        "Сумма с НДС": "amount_gross",
        "Дата документа": "document_date",
        "Тип документа": "document_type",
        "Документ прихода": "document_reference",
        "Контрагент": "counterparty",
        "Валюта": "currency",
    }
    return [_mapping(field, column_by_header[header], row) for header, field in fields.items() if header in column_by_header]


def _flat_region(headers: list[str], *, region_id: str, start: int, end: int, header_rows: list[int]) -> dict:
    event_mappings = _flat_mappings(headers, header_rows[-1])
    # The helper is for one-level known headers; multi-row plans replace evidence refs explicitly.
    return {
        "region_id": region_id,
        "start_row": start,
        "end_row": end,
        "start_column": 1,
        "end_column": len(headers),
        "layout_type": "flat",
        "group_header_rows": [],
        "event_header_rows": header_rows,
        "group_field_mappings": [],
        "event_field_mappings": event_mappings,
    }


def _candidate(source: bytes, regions: list[dict], *, sheet_name: str = "TDSheet") -> dict:
    return {
        "format_version": PLAN_FORMAT_VERSION,
        "schema_version": PLAN_SCHEMA_VERSION,
        "source_sha256": hashlib.sha256(source).hexdigest(),
        "parser_version": PARSER_VERSION,
        "sheet_name": sheet_name,
        "scope": "selected_sheet_all_rows",
        "role_rules": list(PLAN_ROLE_RULES),
        "regions": regions,
    }


def _confirmed(path: Path, plan: dict) -> dict:
    digest = interpretation_plan_sha256(plan)
    assert digest is not None
    return recheck_confirmed_interpretation_plan(
        path,
        plan,
        confirmed_source_sha256=plan["source_sha256"],
        confirmed_plan_sha256=digest,
    )


def _known_flat(path: Path) -> tuple[bytes, dict]:
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС",
        "Сумма с НДС", "Дата документа", "Тип документа", "Документ прихода", "Контрагент", "Валюта",
    ]
    row = [
        "ITEM-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 2, 1),
        "Поступление товаров и услуг", "Поступление №1", "Поставщик A", "RUB",
    ]
    source = _save_workbook(path, [headers, row])
    return source, _candidate(source, [_flat_region(headers, region_id="section-a", start=1, end=2, header_rows=[1])])


def test_unknown_flat_multilevel_merged_header_is_confirmed_and_reparsed_from_source(tmp_path):
    path = tmp_path / "multilevel.xlsx"
    rows = [
        ["Legacy code", "Material", "Measure", "Movement", None, None, "Document", None, None, "Supplier", "Currency"],
        ["Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС", "Сумма с НДС", "Дата документа", "Тип документа", "Документ прихода", "Контрагент", "Валюта"],
        ["ITEM-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 2, 1), "Поступление товаров и услуг", "Поступление №1", "Поставщик A", "RUB"],
    ]
    source = _save_workbook(path, rows, merges=("D1:F1", "G1:I1"))
    headers = rows[1]
    fields = [
        ("item_code", 1), ("item_name", 2), ("unit", 3), ("quantity", 4),
        ("reported_unit_price_gross", 5), ("amount_gross", 6), ("document_date", 7),
        ("document_type", 8), ("document_reference", 9), ("counterparty", 10), ("currency", 11),
    ]
    region = _flat_region(headers, region_id="merged-flat", start=1, end=3, header_rows=[1, 2])
    region["event_field_mappings"] = [
        {"field": field, "column_index": column, "evidence_cell_refs": [f"{_column_name(column)}2"]}
        for field, column in fields
    ]
    plan = _candidate(source, [region])

    candidate = inspect_workbook_interpretation_plan(path, plan)
    result = _confirmed(path, plan)

    assert candidate["status"] == "candidate_verified_for_human_confirmation"
    assert candidate["scope"] == "selected_sheet_only"
    assert result["status"] == "verified_for_human_review"
    assert result["events"][0]["source_row"] == 3
    assert result["events"][0]["item_name"] == "Клапан М-500"
    assert result["events"][0]["quantity"] == "2"
    assert result["events"][0]["reported_unit_price"] == "10"
    assert result["events"][0]["event_source_cells"]["reported_unit_price_gross"] == "E3"
    assert result["row_ledger"][0]["source_row"] == 1
    assert result["row_ledger"][1]["source_row"] == 2
    assert result["row_ledger"][-1]["classification_basis"]["structure_plan_sha256"] == result["plan_sha256"]
    assert result["events"][0]["price_usable"] is True
    assert result["activation_performed"] is False
    assert result["snapshot_created"] is False
    assert result["offer_created"] is False


def test_sequential_sections_use_independent_reordered_mappings_and_keep_row_lineage(tmp_path):
    path = tmp_path / "sections.xlsx"
    headers_a = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС", "Сумма с НДС",
        "Дата документа", "Тип документа", "Документ прихода", "Контрагент", "Валюта",
    ]
    row_a = ["A-1", "Клапан A", "шт", 2, 10, 20, datetime(2026, 2, 1), "Поступление товаров и услуг", "Поступление A", "Поставщик A", "RUB"]
    headers_b = [
        "Валюта", "Документ прихода", "Контрагент", "Сумма с НДС", "Цена с НДС", "Количество",
        "Ед. изм.", "Наименование", "Код номенклатуры", "Тип документа", "Дата документа",
    ]
    row_b = ["RUB", "Поступление B", "Поставщик B", 36, 12, 3, "шт", "Клапан B", "B-1", "Поступление товаров и услуг", datetime(2026, 2, 2)]
    source = _save_workbook(path, [headers_a, row_a, [], headers_b, row_b])
    region_a = _flat_region(headers_a, region_id="section-a", start=1, end=3, header_rows=[1])
    region_b = _flat_region(headers_b, region_id="section-b", start=4, end=5, header_rows=[4])
    for mapping in region_b["event_field_mappings"]:
        mapping["evidence_cell_refs"] = [f"{_column_name(mapping['column_index'])}4"]
    plan = _candidate(source, [region_a, region_b])

    result = _confirmed(path, plan)

    assert result["status"] == "verified_for_human_review"
    assert [event["source_row"] for event in result["events"]] == [2, 5]
    assert [event["item_name"] for event in result["events"]] == ["Клапан A", "Клапан B"]
    assert [event["effective_unit_price"] for event in result["events"]] == ["10", "12"]
    assert result["events"][1]["event_source_cells"]["reported_unit_price_gross"] == "E5"
    assert [region["region_id"] for region in inspect_workbook_interpretation_plan(path, plan)["regions"]] == ["section-a", "section-b"]
    assert [row["source_row"] for row in result["row_ledger"] if row["role"] == "event"] == [2, 5]
    assert result["activation_performed"] is False and result["offer_created"] is False


def test_mixed_flat_and_grouped_sections_reset_context_and_keep_independent_maps(tmp_path):
    path = tmp_path / "mixed-layout.xlsx"
    flat_headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС",
        "Сумма с НДС", "Дата документа", "Тип документа", "Документ прихода",
    ]
    flat_event = ["A-1", "Клапан A", "шт", 2, 10, 20, datetime(2026, 2, 1), "Поступление товаров и услуг", "Поступление A"]
    group_headers = ["Код номенклатуры", "Номенклатура, ед. изм.", "Ед. изм.", None, None, None, None, None, None]
    event_headers = [None, "Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Тип документа", "Документ прихода", "Контрагент", "Валюта"]
    group_row = ["B-1", "Номенклатура: Клапан B", "шт", None, None, None, None, None, None]
    detail_row = [None, 12, 3, 36, datetime(2026, 2, 2), "Поступление товаров и услуг", "Поступление B", "Поставщик B", "RUB"]
    source = _save_workbook(path, [flat_headers, flat_event, group_headers, event_headers, group_row, detail_row])
    flat_region = _flat_region(flat_headers, region_id="flat-a", start=1, end=2, header_rows=[1])
    grouped_region = {
        "region_id": "grouped-b", "start_row": 3, "end_row": 6,
        "start_column": 1, "end_column": 9, "layout_type": "hierarchical_grouped",
        "group_header_rows": [3], "event_header_rows": [4],
        "group_field_mappings": [
            _mapping("item_code", 1, 3), _mapping("item_name", 2, 3), _mapping("unit", 3, 3),
        ],
        "event_field_mappings": [
            _mapping("reported_unit_price_gross", 2, 4), _mapping("quantity", 3, 4),
            _mapping("amount_gross", 4, 4), _mapping("document_date", 5, 4),
            _mapping("document_type", 6, 4), _mapping("document_reference", 7, 4),
            _mapping("counterparty", 8, 4), _mapping("currency", 9, 4),
        ],
    }
    plan = _candidate(source, [flat_region, grouped_region])

    result = _confirmed(path, plan)

    assert result["status"] == "verified_for_human_review"
    assert result["layout_type"] == "mixed"
    assert [event["source_row"] for event in result["events"]] == [2, 6]
    assert [event["item_name"] for event in result["events"]] == ["Клапан A", "Клапан B"]
    assert result["events"][1]["group_source_row"] == 5
    assert result["events"][1]["event_source_cells"]["reported_unit_price_gross"] == "B6"
    assert [row["source_row"] for row in result["row_ledger"] if row["role"] == "event"] == [2, 6]
    assert result["activation_performed"] is False and result["offer_created"] is False


def test_nested_groups_subtotal_and_repeated_header_start_a_fresh_context(tmp_path):
    path = tmp_path / "nested.xlsx"
    rows = [
        ["Код номенклатуры", "Номенклатура, ед. изм.", "Ед. изм.", None, None, None, None, None, None],
        [None, "Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Тип документа", "Документ прихода", "Контрагент", "Валюта"],
        [None, "Раздел: Арматура", None, None, None, None, None, None, None],
        [None, "Подгруппа: Клапаны", None, None, None, None, None, None, None],
        ["ITEM-A", "Номенклатура: Клапан A", "шт", None, None, None, None, None, None],
        [None, 10, 2, 20, datetime(2026, 2, 1), "Поступление товаров и услуг", "Поступление A", "Поставщик A", "RUB"],
        [None, "Итого по подгруппе", None, None, None, None, None, None, None],
        [None, None, None, None, None, None, None, None, None],
        ["Ед. изм.", "Номенклатура, ед. изм.", "Код номенклатуры", None, None, None, None, None, None],
        ["Цена с НДС", None, "Количество", "Сумма с НДС", "Дата документа", "Тип документа", "Документ прихода", "Контрагент", "Валюта"],
        ["шт", "Номенклатура: Клапан B", "ITEM-B", None, None, None, None, None, None],
        [12, None, 3, 36, datetime(2026, 2, 2), "Поступление товаров и услуг", "Поступление B", "Поставщик B", "RUB"],
    ]
    source = _save_workbook(path, rows)

    def grouped_region(region_id: str, start: int, end: int, group_row: int, event_row: int, *, reordered: bool) -> dict:
        if not reordered:
            group = [_mapping("item_code", 1, group_row), _mapping("item_name", 2, group_row), _mapping("unit", 3, group_row)]
            event = [
                _mapping("reported_unit_price_gross", 2, event_row), _mapping("quantity", 3, event_row),
                _mapping("amount_gross", 4, event_row), _mapping("document_date", 5, event_row),
                _mapping("document_type", 6, event_row), _mapping("document_reference", 7, event_row),
                _mapping("counterparty", 8, event_row), _mapping("currency", 9, event_row),
            ]
        else:
            group = [_mapping("unit", 1, group_row), _mapping("item_name", 2, group_row), _mapping("item_code", 3, group_row)]
            event = [
                _mapping("reported_unit_price_gross", 1, event_row), _mapping("quantity", 3, event_row),
                _mapping("amount_gross", 4, event_row), _mapping("document_date", 5, event_row),
                _mapping("document_type", 6, event_row), _mapping("document_reference", 7, event_row),
                _mapping("counterparty", 8, event_row), _mapping("currency", 9, event_row),
            ]
        return {
            "region_id": region_id, "start_row": start, "end_row": end,
            "start_column": 1, "end_column": 9, "layout_type": "hierarchical_grouped",
            "group_header_rows": [group_row], "event_header_rows": [event_row],
            "group_field_mappings": group, "event_field_mappings": event,
        }

    plan = _candidate(source, [
        grouped_region("group-a", 1, 8, 1, 2, reordered=False),
        grouped_region("group-b", 9, 12, 9, 10, reordered=True),
    ])

    result = _confirmed(path, plan)

    assert result["status"] == "verified_for_human_review"
    assert [event["source_row"] for event in result["events"]] == [6, 12]
    assert [event["item_name"] for event in result["events"]] == ["Клапан A", "Клапан B"]
    assert [event["effective_unit_price"] for event in result["events"]] == ["10", "12"]
    assert result["events"][0]["group_source_row"] == 5
    assert result["events"][0]["group_source_cells"]["item_name"] == "B5"
    assert result["events"][1]["group_source_row"] == 11
    assert result["row_roles"]["total"] == 1
    assert result["row_ledger"][-1]["classification_basis"]["plan_region_id"] == "group-b"
    assert result["activation_performed"] is False and result["snapshot_created"] is False


def test_unknown_headers_require_bound_confirmation_but_never_create_offer_or_snapshot(tmp_path):
    path = tmp_path / "unknown.xlsx"
    headers = [
        "Legacy code", "Part description", "Measure label", "Received count", "Purchase tariff",
        "Extended total", "Posting date", "Posted movement", "External document", "Supplier title", "Currency title",
    ]
    row = ["ITEM-X", "Штуцер 1/2", "шт", 2, 7, 14, datetime(2026, 2, 1), "Поступление товаров и услуг", "Поступление X", "Поставщик X", "RUB"]
    source = _save_workbook(path, [headers, row])
    plan = _candidate(source, [_flat_region(headers, region_id="unknown-flat", start=1, end=2, header_rows=[1])])
    unknown_fields = [
        "item_code", "item_name", "unit", "quantity", "reported_unit_price_gross", "amount_gross",
        "document_date", "document_type", "document_reference", "counterparty", "currency",
    ]
    plan["regions"][0]["event_field_mappings"] = [
        _mapping(field, index, 1) for index, field in enumerate(unknown_fields, start=1)
    ]

    candidate = inspect_workbook_interpretation_plan(path, plan)
    result = _confirmed(path, plan)

    assert candidate["status"] == "candidate_verified_for_human_confirmation"
    assert any(reason.startswith("unknown_header_requires_confirmation") for reason in candidate["reasons"])
    assert result["status"] == "verified_for_human_review"
    assert result["events"][0]["source_facts"]["reported_unit_price_gross"] == "7"
    assert result["events"][0]["source_facts"]["tax_basis_status"] == "unknown"
    assert result["offer_created"] is False
    assert result["snapshot_created"] is False
    assert result["snapshot_activation_allowed"] is False


def test_unclassified_single_cell_preamble_remains_visible_as_uncertain(tmp_path):
    path = tmp_path / "preamble.xlsx"
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС",
        "Сумма с НДС", "Дата документа", "Тип документа", "Документ прихода", "Контрагент", "Валюта",
    ]
    row = ["ITEM-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 2, 1), "Поступление товаров и услуг", "Поступление №1", "Поставщик", "RUB"]
    source = _save_workbook(path, [["Report title"], headers, row])
    plan = _candidate(source, [_flat_region(headers, region_id="section-a", start=2, end=3, header_rows=[2])])

    candidate = inspect_workbook_interpretation_plan(path, plan)
    result = _confirmed(path, plan)

    assert candidate["status"] == "candidate_verified_for_human_confirmation"
    assert "unclassified_single_cell_preamble_row_1" in candidate["reasons"]
    assert result["status"] == "verified_for_human_review"
    assert result["events"][0]["source_row"] == 3
    assert result["row_ledger"][0]["role"] == "uncertain"
    assert result["row_ledger"][0]["status"] == "uncertain"
    assert result["row_ledger"][0]["classification_basis"]["structure_plan_sha256"] == result["plan_sha256"]
    assert result["activation_performed"] is False and result["offer_created"] is False


def test_a_single_unmapped_populated_source_column_is_rejected(tmp_path):
    path = tmp_path / "unmapped-single-cell.xlsx"
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС",
        "Сумма с НДС", "Дата документа", "Тип документа", "Документ прихода", "Контрагент", "Валюта",
    ]
    row = ["ITEM-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 2, 1), "Поступление товаров и услуг", "Поступление №1", "Поставщик", "RUB", "Unmapped fact"]
    source = _save_workbook(path, [headers + [None], row])
    region = _flat_region(headers, region_id="section-a", start=1, end=2, header_rows=[1])
    region["end_column"] = 12
    plan = _candidate(source, [region])

    result = inspect_workbook_interpretation_plan(path, plan)

    assert result["status"] == "rejected"
    assert any("unmapped populated columns" in reason for reason in result["reasons"])


def test_plan_binding_and_adversarial_fields_fail_closed(tmp_path):
    path = tmp_path / "known.xlsx"
    source, plan = _known_flat(path)
    digest = interpretation_plan_sha256(plan)
    assert validate_interpretation_plan_candidate(plan)

    assert recheck_confirmed_interpretation_plan(
        path, plan, confirmed_source_sha256="0" * 64, confirmed_plan_sha256=digest,
    )["status"] == "rejected"
    assert recheck_confirmed_interpretation_plan(
        path, plan, confirmed_source_sha256=plan["source_sha256"], confirmed_plan_sha256="0" * 64,
    )["status"] == "rejected"
    assert not validate_interpretation_plan_candidate({**plan, "human_confirmed": True})
    assert not validate_interpretation_plan_candidate({**plan, "safe_match_allowed": True})
    assert not validate_interpretation_plan_candidate({**plan, "price": "0.01"})
    assert not validate_interpretation_plan_candidate({**plan, "row_roles": {"2": "service"}})
    assert not validate_interpretation_plan_candidate({**plan, "role_rules": ["mark_all_rows_service"]})
    assert not validate_interpretation_plan_candidate({**plan, "regions": plan["regions"] * 17})

    changed = deepcopy(plan)
    price = next(item for item in changed["regions"][0]["event_field_mappings"] if item["field"] == "reported_unit_price_gross")
    price["column_index"] = 6
    price["evidence_cell_refs"] = ["F1"]
    result = recheck_confirmed_interpretation_plan(
        path, changed, confirmed_source_sha256=plan["source_sha256"], confirmed_plan_sha256=digest,
    )
    assert result["status"] == "rejected"
    assert result["activation_performed"] is False

    changed_tail = deepcopy(plan)
    changed_tail["regions"][0]["end_row"] = 1
    inspection = inspect_workbook_interpretation_plan(path, changed_tail)
    assert inspection["status"] == "rejected"
    assert any("cover_sheet_tail" in reason for reason in inspection["reasons"])

    changed_source = deepcopy(plan)
    changed_source["source_sha256"] = "0" * 64
    assert inspect_workbook_interpretation_plan(path, changed_source)["status"] == "rejected"


def test_known_header_semantic_conflicts_and_overlapping_regions_are_rejected(tmp_path):
    path = tmp_path / "known.xlsx"
    source, plan = _known_flat(path)

    conflict = deepcopy(plan)
    item_name = next(item for item in conflict["regions"][0]["event_field_mappings"] if item["field"] == "item_name")
    price = next(item for item in conflict["regions"][0]["event_field_mappings"] if item["field"] == "reported_unit_price_gross")
    item_name["column_index"], price["column_index"] = price["column_index"], item_name["column_index"]
    item_name["evidence_cell_refs"], price["evidence_cell_refs"] = ["E1"], ["B1"]
    assert inspect_workbook_interpretation_plan(path, conflict)["status"] == "rejected"

    overlapping = deepcopy(plan)
    second = deepcopy(overlapping["regions"][0])
    second["region_id"] = "second"
    overlapping["regions"] = [overlapping["regions"][0], second]
    assert not validate_interpretation_plan_candidate(overlapping)


def test_plan_v2_does_not_change_the_p4_2_v1_suggestion_contract(tmp_path):
    from scripts.one_c_history_qwen_suggestion import validate_qwen_suggestion
    headers = [
        "Код номенклатуры", "Наименование", "Артикул", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Дата документа", "Тип документа",
        "Документ прихода", "Контрагент", "Валюта",
    ]
    path = tmp_path / "legacy.xlsx"
    source = _save_workbook(path, [headers, ["ITEM", "Шайба", "S1", "шт", 1, 10, 10, datetime(2026, 2, 1), "Поступление товаров и услуг", "Поступление №1", "Поставщик", "RUB"]])
    suggestion = {
        "format_version": "one_c_qwen_suggestion_v1",
        "source_sha256": hashlib.sha256(source).hexdigest(),
        "sheet_name": "TDSheet",
        "source_row": 1,
        "evidence_cell_refs": ["A1", "B1"],
        "proposed_role": "header",
        "proposed_field_mappings": [{"field": "item_name", "column_index": 2}],
        "confidence": 0.8,
        "rationale_code": "manual_header_mapping",
        "requires_human_review": True,
    }
    assert validate_qwen_suggestion(suggestion)
