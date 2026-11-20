"""Offline validation for inert 1C structure suggestions.

This module never calls a model, changes an XLSX, writes an import snapshot, or
activates a mapping. A confirmed mapping is only re-run through the existing
deterministic parser so a human can review its row ledger before any other flow.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from averon_import.services.one_c_history.models import FIELD_NAMES
from averon_import.services.one_c_history.xlsx_import import (
    MAX_COLUMNS,
    MAX_EXCEL_COLUMNS,
    MAX_EXCEL_ROWS,
    MAX_HEADER_SCAN_ROWS,
    MAX_UPLOAD_BYTES,
    PARSER_VERSION,
    OneCImportError,
    _HEADER_ALIAS_FIELDS,
    _check_data_row_limit,
    _header_key,
    _open_workbook,
    inspect_sheet_mapping,
    parse_workbook,
)

SCHEMA_PATH = ROOT / "tests" / "data" / "one_c_history_benchmark" / "qwen_suggestion_v1.schema.json"
_COORDINATE_RE = re.compile(r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")
_RATIONALE_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


def validate_qwen_suggestion(payload: object) -> bool:
    """Validate the existing qwen_suggestion_v1 shape without extra packages."""
    if not isinstance(payload, dict):
        return False
    try:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        properties = schema["properties"]
        required = set(schema["required"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if schema.get("additionalProperties") is not False or set(payload) != required:
        return False
    if payload.get("format_version") != properties["format_version"].get("const"):
        return False
    source_sha = payload.get("source_sha256")
    if not isinstance(source_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", source_sha):
        return False
    sheet_name = payload.get("sheet_name")
    if (
        not isinstance(sheet_name, str) or not sheet_name.strip()
        or len(sheet_name) > properties["sheet_name"]["maxLength"]
    ):
        return False
    source_row = payload.get("source_row")
    if type(source_row) is not int or not properties["source_row"]["minimum"] <= source_row <= min(
        properties["source_row"]["maximum"], MAX_EXCEL_ROWS,
    ):
        return False
    refs = payload.get("evidence_cell_refs")
    refs_schema = properties["evidence_cell_refs"]
    if (
        not isinstance(refs, list) or not refs_schema["minItems"] <= len(refs) <= refs_schema["maxItems"]
        or any(not isinstance(ref, str) or not _COORDINATE_RE.fullmatch(ref) for ref in refs)
        or len(set(refs)) != len(refs)
    ):
        return False
    role_schema = properties["proposed_role"]
    if not isinstance(payload.get("proposed_role"), str) or payload["proposed_role"] not in role_schema["enum"]:
        return False
    mappings = payload.get("proposed_field_mappings")
    mapping_schema = properties["proposed_field_mappings"]
    if not isinstance(mappings, list) or len(mappings) > mapping_schema["maxItems"]:
        return False
    seen_fields: set[str] = set()
    seen_columns: set[int] = set()
    schema_fields = set(properties["proposed_field_mappings"]["items"]["properties"]["field"]["enum"])
    for mapping in mappings:
        if not isinstance(mapping, dict) or set(mapping) != {"field", "column_index"}:
            return False
        field = mapping.get("field")
        column_index = mapping.get("column_index")
        if (
            not isinstance(field, str)
            or field not in schema_fields
            or type(column_index) is not int
            or not mapping_schema["items"]["properties"]["column_index"]["minimum"] <= column_index
            <= min(mapping_schema["items"]["properties"]["column_index"]["maximum"], MAX_EXCEL_COLUMNS)
            or field in seen_fields
            or column_index in seen_columns
        ):
            return False
        seen_fields.add(field)
        seen_columns.add(column_index)
    confidence = payload.get("confidence")
    confidence_schema = properties["confidence"]
    if (
        isinstance(confidence, bool) or not isinstance(confidence, (int, float))
        or not confidence_schema["minimum"] <= confidence <= confidence_schema["maximum"]
    ):
        return False
    if not isinstance(payload.get("rationale_code"), str) or not _RATIONALE_RE.fullmatch(payload["rationale_code"]):
        return False
    return payload.get("requires_human_review") is True


def _read_bounded_source(path: Path) -> bytes:
    try:
        with path.open("rb") as source:
            data = source.read(MAX_UPLOAD_BYTES + 1)
    except OSError as exc:
        raise OneCImportError("Не удалось прочитать исходную книгу XLSX.") from exc
    if len(data) > MAX_UPLOAD_BYTES:
        raise OneCImportError("Исходная книга превышает лимит размера XLSX.")
    if not data:
        raise OneCImportError("Исходная книга XLSX пуста.")
    return data


@contextmanager
def _verified_workbook_copy(source_path: Path, expected_sha256: str) -> Iterator[tuple[Path, bytes]]:
    """Pin validation and parser reads to one byte-for-byte source image."""
    payload = _read_bounded_source(source_path)
    actual_sha256 = hashlib.sha256(payload).hexdigest()
    if actual_sha256 != expected_sha256:
        raise OneCImportError("SHA-256 исходной книги не совпадает с подсказкой.")
    with tempfile.TemporaryDirectory(prefix="onec-qwen-suggestion-") as directory:
        copy_path = Path(directory) / "source.xlsx"
        copy_path.write_bytes(payload)
        yield copy_path, payload


def _mapping_evidence(
    payload: dict[str, Any], headers: list[str], source_row: int, evidence_refs: set[str],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Resolve suggested columns against source header cells, never model text."""
    checks: list[dict[str, Any]] = []
    errors: list[str] = []
    review_reasons: list[str] = []
    mappings = payload["proposed_field_mappings"]
    if payload["proposed_role"] != "header":
        row_values = headers
        for mapping in mappings:
            field = mapping["field"]
            column_index = mapping["column_index"]
            coordinate = f"{_excel_column_name(column_index)}{source_row}"
            if coordinate not in evidence_refs:
                errors.append(f"mapping evidence is missing source coordinate {coordinate}")
                continue
            if column_index > len(row_values) or not row_values[column_index - 1].strip():
                errors.append(f"mapping column {column_index} has no source cell value")
                continue
            checks.append({
                "field": field,
                "column_index": column_index,
                "coordinate": coordinate,
                "source_value": row_values[column_index - 1],
                "header_alias_match": None,
            })
        review_reasons.append("mapping_requires_a_header_role" if mappings else "row_role_requires_human_review")
        return checks, errors, review_reasons
    mapped_fields = {item["field"] for item in mappings}
    if "item_name" not in mapped_fields or not mapped_fields.intersection(
        {"quantity", "reported_unit_price_gross", "amount_gross"}
    ):
        review_reasons.append("mapping_is_incomplete_for_deterministic_import")
    for mapping in mappings:
        field = mapping["field"]
        column_index = mapping["column_index"]
        coordinate = f"{_excel_column_name(column_index)}{source_row}"
        if coordinate not in evidence_refs:
            errors.append(f"mapping evidence is missing source coordinate {coordinate}")
            continue
        if column_index > len(headers) or not headers[column_index - 1].strip():
            errors.append(f"mapping column {column_index} has no source header value")
            continue
        header_value = headers[column_index - 1]
        normalized_header = _header_key(header_value)
        recognized_fields = _HEADER_ALIAS_FIELDS.get(normalized_header, ())
        if recognized_fields and field not in recognized_fields:
            errors.append(
                f"mapping conflict at {coordinate}: source header does not identify {field}"
            )
            continue
        if not recognized_fields:
            review_reasons.append(f"unrecognized_source_header:{coordinate}")
        matching_columns = [
            index for index, header in enumerate(headers, start=1)
            if field in _HEADER_ALIAS_FIELDS.get(_header_key(header), ())
        ]
        if len(matching_columns) > 1:
            review_reasons.append(f"duplicate_source_header:{field}")
        checks.append({
            "field": field,
            "column_index": column_index,
            "coordinate": coordinate,
            "source_header": header_value,
            "header_alias_match": field in recognized_fields,
        })
    return checks, errors, review_reasons


def _excel_column_name(column_index: int) -> str:
    result = ""
    while column_index:
        column_index, remainder = divmod(column_index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def inspect_qwen_suggestion(workbook_path: Path, payload: object) -> dict[str, Any]:
    """Check an inert suggestion against exact source bytes and cells."""
    if not validate_qwen_suggestion(payload):
        return {
            "status": "rejected", "reasons": ["suggestion_does_not_match_qwen_suggestion_v1"],
            "snapshot_activation_allowed": False,
        }
    assert isinstance(payload, dict)
    expected_sha = payload["source_sha256"]
    try:
        with _verified_workbook_copy(Path(workbook_path), expected_sha) as (pinned_path, source_bytes):
            workbook, normalized = _open_workbook(pinned_path)
            try:
                sheet_name = payload["sheet_name"]
                if sheet_name not in workbook.sheetnames:
                    return {
                        "status": "rejected", "reasons": ["suggested_sheet_not_in_source"],
                        "snapshot_activation_allowed": False,
                    }
                sheet = workbook[sheet_name]
                if (sheet.max_column or 0) > MAX_COLUMNS:
                    return {
                        "status": "rejected", "reasons": ["source_sheet_exceeds_import_column_limit"],
                        "snapshot_activation_allowed": False,
                    }
                source_row = payload["source_row"]
                if source_row > (sheet.max_row or 0):
                    return {
                        "status": "rejected", "reasons": ["suggested_row_not_in_source"],
                        "snapshot_activation_allowed": False,
                    }
                if payload["proposed_role"] == "header":
                    _check_data_row_limit(sheet, source_row + 1)
                evidence_refs = set(payload["evidence_cell_refs"])
                evidence_cells: list[dict[str, Any]] = []
                errors: list[str] = []
                for coordinate in payload["evidence_cell_refs"]:
                    from openpyxl.utils.cell import coordinate_to_tuple

                    row_number, column_number = coordinate_to_tuple(coordinate)
                    if row_number != source_row:
                        errors.append(f"evidence coordinate {coordinate} does not reference source_row")
                        continue
                    if column_number > MAX_COLUMNS or row_number > MAX_EXCEL_ROWS:
                        errors.append(f"evidence coordinate {coordinate} exceeds import bounds")
                        continue
                    cell = sheet[coordinate]
                    if cell.data_type == "f":
                        errors.append(f"evidence coordinate {coordinate} contains a formula")
                        continue
                    if cell.value is None or not str(cell.value).strip():
                        errors.append(f"evidence coordinate {coordinate} is empty in the source XLSX")
                        continue
                    evidence_cells.append({"coordinate": coordinate, "value": str(cell.value)})
                row_values = next(
                    sheet.iter_rows(min_row=source_row, max_row=source_row, values_only=True), ()
                )
                headers = [str(value).strip() if value is not None else "" for value in row_values[:MAX_COLUMNS]]
                mapping_checks, mapping_errors, review_reasons = _mapping_evidence(
                    payload, headers, source_row, evidence_refs,
                )
                if payload["proposed_role"] == "header" and source_row > MAX_HEADER_SCAN_ROWS:
                    review_reasons.append("header_row_outside_supported_parser_scan")
                errors.extend(mapping_errors)
                if errors:
                    return {
                        "status": "rejected", "reasons": errors,
                        "source_sha256": hashlib.sha256(source_bytes).hexdigest(),
                        "sheet_name": sheet_name, "source_row": source_row,
                        "evidence_cells": evidence_cells, "mapping_checks": mapping_checks,
                        "snapshot_activation_allowed": False,
                    }
                if payload["proposed_role"] != "header":
                    review_reasons.append("role_not_deterministically_rechecked")
                status = "human_review_required" if review_reasons else "candidate_verified_for_human_review"
                return {
                    "status": status,
                    "reasons": sorted(set(review_reasons)),
                    "source_sha256": hashlib.sha256(source_bytes).hexdigest(),
                    "sheet_name": sheet_name,
                    "source_row": source_row,
                    "evidence_cells": evidence_cells,
                    "mapping_checks": mapping_checks,
                    "human_confirmation_required": True,
                    "snapshot_activation_allowed": False,
                }
            finally:
                workbook.close()
                if normalized:
                    normalized.unlink(missing_ok=True)
    except OneCImportError as exc:
        return {
            "status": "rejected", "reasons": [str(exc)],
            "snapshot_activation_allowed": False,
        }


def recheck_confirmed_mapping(
    workbook_path: Path,
    payload: object,
    *,
    human_confirmed: bool,
    layout_type: str = "flat",
) -> dict[str, Any]:
    """Re-run a human-approved flat mapping through the deterministic parser.

    This is a parse-only dry run. It does not create a repository, snapshot,
    source archive, sourcing projection, or activation record.
    """
    if human_confirmed is not True:
        return {
            "status": "rejected", "reasons": ["explicit_human_confirmation_required"],
            "activation_performed": False, "snapshot_created": False,
        }
    initial = inspect_qwen_suggestion(workbook_path, payload)
    if initial["status"] == "rejected":
        return {**initial, "activation_performed": False, "snapshot_created": False}
    if layout_type != "flat":
        return {
            "status": "human_review_required", "reasons": ["only_single_header_flat_mapping_is_supported_offline"],
            "activation_performed": False, "snapshot_created": False,
        }
    assert isinstance(payload, dict)
    if payload["proposed_role"] != "header":
        return {
            "status": "human_review_required", "reasons": ["only_header_mapping_can_be_rechecked_offline"],
            "activation_performed": False, "snapshot_created": False,
        }
    mappings = payload["proposed_field_mappings"]
    fields = {mapping["field"] for mapping in mappings}
    if "item_name" not in fields or not fields.intersection(
        {"quantity", "reported_unit_price_gross", "amount_gross"}
    ):
        return {
            "status": "human_review_required", "reasons": ["mapping_is_incomplete_for_deterministic_import"],
            "activation_performed": False, "snapshot_created": False,
        }

    try:
        with _verified_workbook_copy(Path(workbook_path), payload["source_sha256"]) as (pinned_path, source_bytes):
            structure = inspect_sheet_mapping(
                pinned_path, payload["sheet_name"], event_header_row=payload["source_row"],
            )
            headers = structure["headers"]
            if (len(headers) > MAX_COLUMNS) or (structure["header_row"] != payload["source_row"]):
                raise OneCImportError("Подтверждённая строка заголовка не прошла проверку исходной книги.")
            field_mapping: dict[str, int | None] = {field: None for field in FIELD_NAMES}
            for mapping in mappings:
                column = mapping["column_index"]
                if column > len(headers) or not headers[column - 1].strip():
                    raise OneCImportError(f"Столбец {column} не содержит исходный заголовок.")
                field_mapping[mapping["field"]] = column - 1

            parsed = parse_workbook(
                pinned_path,
                filename=Path(workbook_path).name,
                file_sha256=hashlib.sha256(source_bytes).hexdigest(),
                sheet_name=payload["sheet_name"],
                header_row=payload["source_row"],
                headers=headers,
                layout_type="flat",
                field_mapping=field_mapping,
                item_name_parse_strategy="none",
            )
            role_counts: dict[str, int] = {}
            ledger_rows: list[dict[str, Any]] = []
            for row in parsed.row_ledger:
                role_counts[row.role] = role_counts.get(row.role, 0) + 1
                ledger_rows.append({"source_row": row.source_row, "role": row.role, "status": row.status})
            return {
                "status": "verified_for_human_review",
                "source_sha256": parsed.file_sha256,
                "sheet_name": parsed.sheet_name,
                "layout_type": parsed.layout_type,
                "parser_version": PARSER_VERSION,
                "event_source_rows": [event.source_row for event in parsed.events],
                "row_count": len(parsed.row_ledger),
                "row_roles": role_counts,
                "row_ledger": ledger_rows,
                "activation_performed": False,
                "snapshot_created": False,
            }
    except OneCImportError as exc:
        return {
            "status": "rejected", "reasons": [str(exc)],
            "activation_performed": False, "snapshot_created": False,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    parser.add_argument("suggestion", type=Path)
    parser.add_argument("--confirm", action="store_true", help="Confirm the suggestion for parse-only deterministic recheck")
    parser.add_argument("--layout-type", choices=("flat",), default="flat")
    args = parser.parse_args(argv)
    try:
        suggestion = json.loads(args.suggestion.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "rejected", "reasons": [f"invalid_suggestion_file:{exc}"]}, ensure_ascii=False))
        return 2
    result = (
        recheck_confirmed_mapping(
            args.workbook, suggestion, human_confirmed=args.confirm, layout_type=args.layout_type,
        )
        if args.confirm
        else inspect_qwen_suggestion(args.workbook, suggestion)
    )
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result.get("status") in {"candidate_verified_for_human_review", "verified_for_human_review", "human_review_required"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
