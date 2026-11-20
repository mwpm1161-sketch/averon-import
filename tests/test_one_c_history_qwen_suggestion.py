from __future__ import annotations

import hashlib
import json
from pathlib import Path

from openpyxl import Workbook, load_workbook

from scripts.one_c_history_qwen_suggestion import (
    SCHEMA_PATH,
    inspect_qwen_suggestion,
    recheck_confirmed_mapping,
    validate_qwen_suggestion,
)


_KNOWN_HEADERS = [
    "Код номенклатуры", "Наименование", "Артикул", "Ед. изм.", "Количество",
    "Цена с НДС", "Сумма с НДС", "Дата документа", "Тип документа",
    "Документ прихода", "Контрагент", "Валюта",
]
_KNOWN_EVENT = [
    "ITEM-1", "Клапан контрольный", "SKU-1", "шт", 2, 10, 20,
    "11.02.2026", "Поступление товаров и услуг", "Поступление №1", "Поставщик А", "RUB",
]
_KNOWN_MAPPING = [
    ("item_name", 2), ("unit", 4), ("quantity", 5),
    ("reported_unit_price_gross", 6), ("amount_gross", 7),
    ("document_date", 8), ("document_type", 9), ("document_reference", 10),
    ("counterparty", 11), ("currency", 12),
]


def _make_workbook(path: Path, *, headers: list[object] | None = None) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append(headers or _KNOWN_HEADERS)
    sheet.append(_KNOWN_EVENT)
    workbook.save(path)
    workbook.close()
    return path.read_bytes()


def _suggestion(payload: bytes, *, headers: list[object] | None = None) -> dict:
    mappings = _KNOWN_MAPPING
    refs = [f"{_column_name(index)}1" for _, index in mappings]
    return {
        "format_version": "one_c_qwen_suggestion_v1",
        "source_sha256": hashlib.sha256(payload).hexdigest(),
        "sheet_name": "TDSheet",
        "source_row": 1,
        "evidence_cell_refs": refs,
        "proposed_role": "header",
        "proposed_field_mappings": [
            {"field": field, "column_index": index} for field, index in mappings
        ],
        "confidence": 0.72,
        "rationale_code": "header_mapping_candidate",
        "requires_human_review": True,
    }


def _column_name(column: int) -> str:
    result = ""
    while column:
        column, remainder = divmod(column - 1, 26)
        result = chr(65 + remainder) + result
    return result


def test_suggestion_is_checked_against_source_sha_sheet_cells_and_header_mapping(tmp_path):
    workbook_path = tmp_path / "known.xlsx"
    source = _make_workbook(workbook_path)
    suggestion = _suggestion(source)

    result = inspect_qwen_suggestion(workbook_path, suggestion)

    assert result["status"] == "candidate_verified_for_human_review"
    assert result["source_sha256"] == suggestion["source_sha256"]
    assert {cell["coordinate"]: cell["value"] for cell in result["evidence_cells"]}["B1"] == "Наименование"
    assert all(check["header_alias_match"] for check in result["mapping_checks"])
    assert result["human_confirmation_required"] is True
    assert result["snapshot_activation_allowed"] is False


def test_mismatched_hash_sheet_coordinates_and_conflicting_headers_are_rejected(tmp_path):
    workbook_path = tmp_path / "known.xlsx"
    source = _make_workbook(workbook_path)
    valid = _suggestion(source)

    assert inspect_qwen_suggestion(workbook_path, {**valid, "source_sha256": "0" * 64})["status"] == "rejected"
    assert inspect_qwen_suggestion(workbook_path, {**valid, "sheet_name": "Missing"})["status"] == "rejected"
    wrong_row_ref = {**valid, "evidence_cell_refs": ["B2", *valid["evidence_cell_refs"][1:]]}
    assert inspect_qwen_suggestion(workbook_path, wrong_row_ref)["status"] == "rejected"
    wrong_field_column = dict(valid)
    wrong_field_column["proposed_field_mappings"] = [
        {"field": "item_name", "column_index": 6},
        *[
            mapping for mapping in valid["proposed_field_mappings"]
            if mapping["field"] not in {"item_name", "reported_unit_price_gross"}
        ],
    ]
    wrong_field_column["evidence_cell_refs"] = [
        f"{_column_name(mapping['column_index'])}1"
        for mapping in wrong_field_column["proposed_field_mappings"]
    ]
    conflict = inspect_qwen_suggestion(workbook_path, wrong_field_column)
    assert conflict["status"] == "rejected"
    assert any("mapping conflict" in reason for reason in conflict["reasons"])


def test_duplicate_mappings_and_attempted_financial_overrides_are_rejected(tmp_path):
    workbook_path = tmp_path / "known.xlsx"
    source = _make_workbook(workbook_path)
    valid = _suggestion(source)

    duplicate_field = dict(valid)
    duplicate_field["proposed_field_mappings"] = [
        *valid["proposed_field_mappings"], {"field": "item_name", "column_index": 3},
    ]
    duplicate_column = dict(valid)
    duplicate_column["proposed_field_mappings"] = [
        *valid["proposed_field_mappings"], {"field": "article", "column_index": 2},
    ]
    assert not validate_qwen_suggestion(duplicate_field)
    assert not validate_qwen_suggestion(duplicate_column)
    assert not validate_qwen_suggestion({**valid, "currency_value": "EUR"})
    assert not validate_qwen_suggestion({**valid, "price": "0.01"})
    assert not validate_qwen_suggestion({**valid, "evidence_values": {"F1": "999"}})
    assert not validate_qwen_suggestion({**valid, "vat_rate_value": "0%"})
    assert not validate_qwen_suggestion({**valid, "proposed_role": ["event"]})


def test_formula_evidence_and_out_of_import_bounds_are_rejected(tmp_path):
    workbook_path = tmp_path / "formula.xlsx"
    _make_workbook(workbook_path)
    workbook = load_workbook(workbook_path)
    workbook["TDSheet"]["B1"] = "=1+1"
    workbook.save(workbook_path)
    workbook.close()
    formula_suggestion = _suggestion(workbook_path.read_bytes())

    formula_result = inspect_qwen_suggestion(workbook_path, formula_suggestion)
    assert formula_result["status"] == "rejected"
    assert any("contains a formula" in reason for reason in formula_result["reasons"])

    source = _make_workbook(workbook_path)
    out_of_bounds = _suggestion(source)
    out_of_bounds["proposed_field_mappings"] = [
        {"field": "item_name", "column_index": 101},
        *[mapping for mapping in out_of_bounds["proposed_field_mappings"] if mapping["field"] != "item_name"],
    ]
    out_of_bounds["evidence_cell_refs"] = [
        f"{_column_name(mapping['column_index'])}1"
        for mapping in out_of_bounds["proposed_field_mappings"]
    ]
    bounds_result = inspect_qwen_suggestion(workbook_path, out_of_bounds)
    assert bounds_result["status"] == "rejected"
    assert any("exceeds import bounds" in reason for reason in bounds_result["reasons"])


def test_unproven_row_roles_and_unknown_headers_require_manual_review(tmp_path):
    workbook_path = tmp_path / "known.xlsx"
    source = _make_workbook(workbook_path)
    event_suggestion = {
        **_suggestion(source),
        "source_row": 2,
        "evidence_cell_refs": ["B2"],
        "proposed_role": "event",
        "proposed_field_mappings": [],
    }
    role_result = inspect_qwen_suggestion(workbook_path, event_suggestion)
    assert role_result["status"] == "human_review_required"
    assert "role_not_deterministically_rechecked" in role_result["reasons"]

    unknown_headers = [
        "Legacy 1C code", "Part description", "Vendor part number", "Measure label",
        "Received count", "Purchase tariff", "Extended total", "Posting date",
        "Posted movement", "External document", "Supplier title", "Currency title",
    ]
    unknown_path = tmp_path / "unknown.xlsx"
    unknown_bytes = _make_workbook(unknown_path, headers=unknown_headers)
    unknown = _suggestion(unknown_bytes, headers=unknown_headers)
    unknown_result = inspect_qwen_suggestion(unknown_path, unknown)
    assert unknown_result["status"] == "human_review_required"
    assert any(reason.startswith("unrecognized_source_header:") for reason in unknown_result["reasons"])


def test_manual_confirmation_runs_only_parse_and_ledger_recheck(tmp_path):
    workbook_path = tmp_path / "known.xlsx"
    source = _make_workbook(workbook_path)
    suggestion = _suggestion(source)

    without_confirmation = recheck_confirmed_mapping(
        workbook_path, suggestion, human_confirmed=False,
    )
    assert without_confirmation["status"] == "rejected"
    assert without_confirmation["reasons"] == ["explicit_human_confirmation_required"]

    result = recheck_confirmed_mapping(workbook_path, suggestion, human_confirmed=True)

    assert result["status"] == "verified_for_human_review"
    assert result["event_source_rows"] == [2]
    assert result["row_roles"] == {"header": 1, "event": 1}
    assert result["activation_performed"] is False
    assert result["snapshot_created"] is False


def test_unknown_but_human_approved_flat_header_is_reparsed_without_activation(tmp_path):
    headers = [
        "Legacy 1C code", "Part description", "Vendor part number", "Measure label",
        "Received count", "Purchase tariff", "Extended total", "Posting date",
        "Posted movement", "External document", "Supplier title", "Currency title",
    ]
    workbook_path = tmp_path / "unknown.xlsx"
    source = _make_workbook(workbook_path, headers=headers)
    suggestion = _suggestion(source, headers=headers)

    result = recheck_confirmed_mapping(workbook_path, suggestion, human_confirmed=True)

    assert result["status"] == "verified_for_human_review"
    assert result["event_source_rows"] == [2]
    assert result["activation_performed"] is False
    assert result["snapshot_created"] is False


def test_duplicate_header_mapping_never_auto_verifies(tmp_path):
    headers = [*_KNOWN_HEADERS, "Цена"]
    workbook_path = tmp_path / "duplicate.xlsx"
    source = _make_workbook(workbook_path, headers=headers)
    suggestion = _suggestion(source, headers=headers)

    result = inspect_qwen_suggestion(workbook_path, suggestion)

    assert result["status"] == "human_review_required"
    assert "duplicate_source_header:reported_unit_price_gross" in result["reasons"]


def test_confirmation_does_not_accept_stale_workbook_bytes(tmp_path):
    workbook_path = tmp_path / "source.xlsx"
    original = _make_workbook(workbook_path)
    suggestion = _suggestion(original)
    workbook_path.write_bytes(original + b"changed")

    result = recheck_confirmed_mapping(workbook_path, suggestion, human_confirmed=True)

    assert result["status"] == "rejected"
    assert any("SHA-256" in reason for reason in result["reasons"])
    assert result["activation_performed"] is False


def test_schema_is_the_review_only_v1_contract():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert schema["properties"]["requires_human_review"] == {"const": True}
    assert "price" not in schema["properties"]
    assert "price_usable" not in schema["properties"]
    assert "ledger_status" not in schema["properties"]
