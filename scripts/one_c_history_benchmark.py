"""Offline gold benchmark for the deterministic 1C XLSX history path.

Run with ``python scripts/one_c_history_benchmark.py``. Each synthetic workbook
is generated in a temporary directory and imported only into a temporary local
SQLite database. No network or model calls are made.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from typing import Any
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import UploadFile
from openpyxl import Workbook

from averon_import.services.one_c_history.models import ImportMappingRequest
from averon_import.services.one_c_history.repository import OneCHistoryRepository
from averon_import.services.one_c_history.service import OneCHistoryImportService
from averon_import.services.one_c_history.xlsx_import import OneCImportError, PARSER_VERSION
from averon_import.services.sourcing.models import ProductIntent
from averon_import.services.sourcing.providers.one_c_history import OneCHistoryProvider


DEFAULT_MANIFEST = ROOT / "tests" / "data" / "one_c_history_benchmark" / "gold_v1.json"
DEFAULT_SUGGESTION_SCHEMA = ROOT / "tests" / "data" / "one_c_history_benchmark" / "qwen_suggestion_v1.schema.json"
_SUGGESTION_KEYS = {
    "format_version", "source_sha256", "sheet_name", "source_row", "evidence_cell_refs",
    "proposed_role", "proposed_field_mappings", "confidence", "rationale_code",
    "requires_human_review",
}
_SUGGESTED_ROLES = {"header", "group", "event", "total", "service", "uncertain"}
_SUGGESTED_FIELDS = {
    "item_code", "item_name", "unit", "quantity", "reported_unit_price_gross", "amount_gross",
    "document_date", "document_type", "document_reference", "counterparty", "contract", "article",
    "manufacturer", "characteristic", "supplier_code", "supplier_inn", "vat_rate", "currency",
    "organization", "document_stable_reference", "document_line_number", "warehouse",
}


def validate_qwen_suggestion(payload: object) -> bool:
    """Validate an inert structural hint; this function never applies a hint."""
    if not isinstance(payload, dict) or set(payload) != _SUGGESTION_KEYS:
        return False
    if payload.get("format_version") != "one_c_qwen_suggestion_v1":
        return False
    source_sha = payload.get("source_sha256")
    if not isinstance(source_sha, str) or len(source_sha) != 64 or any(ch not in "0123456789abcdef" for ch in source_sha):
        return False
    if not isinstance(payload.get("sheet_name"), str) or not payload["sheet_name"].strip() or len(payload["sheet_name"]) > 128:
        return False
    if type(payload.get("source_row")) is not int or not 1 <= payload["source_row"] <= 1_048_576:
        return False
    refs = payload.get("evidence_cell_refs")
    if (
        not isinstance(refs, list) or not refs or len(refs) > 100
        or any(not isinstance(ref, str) or not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,6}", ref) for ref in refs)
    ):
        return False
    if payload.get("proposed_role") not in _SUGGESTED_ROLES:
        return False
    mappings = payload.get("proposed_field_mappings")
    if not isinstance(mappings, list) or len(mappings) > len(_SUGGESTED_FIELDS):
        return False
    for mapping in mappings:
        if (
            not isinstance(mapping, dict)
            or set(mapping) != {"field", "column_index"}
            or mapping.get("field") not in _SUGGESTED_FIELDS
            or type(mapping.get("column_index")) is not int
            or not 1 <= mapping["column_index"] <= 16_384
        ):
            return False
    confidence = payload.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        return False
    if not isinstance(payload.get("rationale_code"), str) or not re.fullmatch(
        r"[a-z][a-z0-9_]{1,63}", payload["rationale_code"],
    ):
        return False
    return payload.get("requires_human_review") is True


def _workbook_bytes(case: dict[str, Any]) -> bytes:
    workbook = Workbook()
    from datetime import datetime
    workbook.properties.created = datetime(2000, 1, 1)
    workbook.properties.modified = datetime(2000, 1, 1)
    first = workbook.active
    sheets = case["workbook"]["sheets"]
    first.title = sheets[0]["name"]
    for sheet_index, sheet_spec in enumerate(sheets):
        sheet = first if sheet_index == 0 else workbook.create_sheet(sheet_spec["name"])
        if sheet_index == 0 and sheet_spec["name"] != first.title:
            sheet.title = sheet_spec["name"]
        for row_number, values in enumerate(sheet_spec["grid"], start=1):
            for column_number, value in enumerate(values, start=1):
                if value is not None:
                    sheet.cell(row=row_number, column=column_number, value=value)
    stream = io.BytesIO()
    workbook.save(stream)
    workbook.close()
    normalized = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(stream.getvalue()), "r") as source:
        with zipfile.ZipFile(normalized, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for source_info in source.infolist():
                info = zipfile.ZipInfo(source_info.filename, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = source_info.external_attr
                info.internal_attr = source_info.internal_attr
                info.flag_bits = source_info.flag_bits
                target.writestr(info, source.read(source_info.filename))
    return normalized.getvalue()


def _decimal_text(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


def _event_view(
    item: object, event: object, ledger: dict[str, dict[str, object]], source_facts: dict[str, object],
) -> dict[str, object]:
    ledger_entry = ledger.get(str(event.source_row), {})
    return {
        "event_id": event.event_id,
        "row": event.source_row,
        "item_code": item.source_item_code or None,
        "item_name": item.display_name,
        "group_unit": source_facts.get("group_unit") or item.raw_unit or None,
        "unit": event.raw_unit or None,
        "quantity": _decimal_text(event.quantity),
        "reported_unit_price": _decimal_text(event.reported_unit_price_gross),
        "amount": _decimal_text(event.amount_gross),
        "effective_price": _decimal_text(event.effective_unit_price_gross),
        "price_usable": event.price_usable,
        "operation_kind": event.operation_kind,
        "operation_status": event.operation_status,
        "operation_basis": event.operation_basis,
        "currency_status": event.currency_status,
        "currency_code": event.currency_code,
        "currency_basis": event.currency_basis,
        "tax_basis_status": event.tax_basis_status,
        "tax_basis": event.tax_basis,
        "tax_basis_basis": event.tax_basis_basis,
        "document_identity_status": event.document_identity_status,
        "document_identity_basis": ledger_entry.get("document_identity_basis"),
        "document_identity_conflict_fields": ledger_entry.get("document_identity_conflict_fields", []),
        "document_type": event.document_type,
        "document_reference": event.document_reference,
        "document_stable_reference": event.document_stable_reference,
        "document_line_number": event.document_line_number,
        "currency_source_value": event.currency_source_value,
        "group_currency_source_value": event.group_currency_source_value,
        "currency_evidence": [list(item) for item in event.currency_evidence],
        "reported_unit_price_header": event.reported_unit_price_header,
        "amount_header": event.amount_header,
        "vat_rate_source_value": event.vat_rate_source_value,
        "vat_rate_header": event.vat_rate_header,
        "tax_basis_evidence": [list(item) for item in event.tax_basis_evidence],
        "group_path": ledger_entry.get("group_path", []),
        "uncertainty_codes": list(ledger_entry.get("uncertainty_codes", [])),
    }


def _ledger_rows(repository: OneCHistoryRepository) -> dict[str, dict[str, object]]:
    connection = repository._connect()
    try:
        rows = connection.execute(
            "SELECT source_row,role,status,classification_basis_json FROM source_row_ledger ORDER BY source_row"
        ).fetchall()
    finally:
        connection.close()
    result: dict[str, dict[str, object]] = {}
    for row in rows:
        basis = json.loads(row["classification_basis_json"])
        result[str(row["source_row"])] = {
            "role": row["role"], "status": row["status"],
            "uncertainty_codes": basis.get("uncertainty_codes", []),
            "document_identity_status": basis.get("document_identity_status"),
            "document_identity_basis": basis.get("document_identity_basis"),
            "document_identity_conflict_fields": basis.get("document_identity_conflict_fields", []),
            "operation_kind": basis.get("operation_kind"),
            "operation_status": basis.get("operation_status"),
            "operation_basis": basis.get("operation_basis"),
            "currency_status": basis.get("currency_status"),
            "currency_code": basis.get("currency_code"),
            "currency_basis": basis.get("currency_basis"),
            "currency_source_value": basis.get("currency_source_value"),
            "group_currency_source_value": basis.get("group_currency_source_value"),
            "currency_evidence": basis.get("currency_evidence", []),
            "tax_basis_status": basis.get("tax_basis_status"),
            "tax_basis": basis.get("tax_basis"),
            "tax_basis_basis": basis.get("tax_basis_basis"),
            "tax_basis_evidence": basis.get("tax_basis_evidence", []),
            "group_vat_rate_source_value": basis.get("group_vat_rate_source_value"),
            "rule": basis.get("rule"), "section_id": basis.get("section_id"),
            "unmapped_cell_coordinates": basis.get("unmapped_cell_coordinates", []),
            "group_path": [
                {key: node.get(key) for key in ("source_row", "label", "role", "depth")}
                for node in basis.get("group_path", []) if isinstance(node, dict)
            ],
        }
    return result


def _event_source_facts(repository: OneCHistoryRepository) -> dict[int, dict[str, object]]:
    connection = repository._connect()
    try:
        rows = connection.execute(
            "SELECT source_row,source_facts_json FROM purchase_events ORDER BY source_row"
        ).fetchall()
    finally:
        connection.close()
    return {int(row["source_row"]): json.loads(row["source_facts_json"]) for row in rows}


async def _activate(service: OneCHistoryImportService, payload: bytes, filename: str) -> tuple[dict[str, Any], dict[str, Any]]:
    preview = await service.create_preview(UploadFile(filename=filename, file=io.BytesIO(payload)))
    request = ImportMappingRequest(
        preview_id=preview["preview_id"], sheet_name=preview["sheet_name"],
        header_row=preview["header_row"], group_header_row=preview.get("group_header_row"),
        event_header_row=preview.get("event_header_row"), layout_type=preview["layout_type"],
        field_mapping=preview["field_mapping"], group_field_mapping=preview.get("group_field_mapping", {}),
        event_field_mapping=preview.get("event_field_mapping", {}),
        item_name_parse_strategy=preview["item_name_parse_strategy"],
    )
    result = await service.import_confirmed(request)
    return preview, result


def _offer_view(offer: object | None, events_by_id: dict[str, dict[str, object]]) -> dict[str, object] | None:
    if offer is None:
        return None
    provenance = offer.data_provenance
    selected_event_id = provenance.get("selected_event_id")
    selected_event = events_by_id.get(selected_event_id) if isinstance(selected_event_id, str) else None
    return {
        "price": _decimal_text(offer.price),
        "currency": offer.currency,
        "offer_id": offer.offer_id,
        "source_item_id": offer.source_item_id,
        "selected_event_id": selected_event_id,
        "selected_event_row": selected_event.get("row") if selected_event else None,
        "latest_event_source_row": provenance.get("latest_event_source_row"),
    }


def _query_outcome(
    provider: OneCHistoryProvider,
    query: dict[str, Any],
    events: list[dict[str, object]],
) -> dict[str, object]:
    intent = ProductIntent(
        source_row_id=f"benchmark:{query['id']}",
        source_text=query.get("name", ""), normalized_name=query.get("name", ""),
        article=query.get("article", ""), unit=query.get("unit", ""),
        attributes=query.get("attributes", {}), required_attributes={}, search_queries=[],
    )
    result = provider.lookup(intent)
    events_by_id = {str(event["event_id"]): event for event in events}
    return {
        "outcome": result.outcome.value,
        "reason_code": result.reason_code,
        "selected_offer": _offer_view(result.selected_offer, events_by_id),
        "candidates": [_offer_view(offer, events_by_id) for offer in result.candidates],
    }


def _run_case(case: dict[str, Any]) -> dict[str, Any]:
    payload = _workbook_bytes(case)
    with tempfile.TemporaryDirectory(prefix="onec-gold-benchmark-") as directory:
        root = Path(directory)
        workbook_path = root / f"{case['id']}.xlsx"
        workbook_path.write_bytes(payload)
        repository = OneCHistoryRepository(root / "db")
        service = OneCHistoryImportService(repository)
        service.temp_root = root / "tmp"
        service.temp_root.mkdir()
        preview = None
        import_result = None
        error = None
        try:
            preview, import_result = asyncio.run(_activate(service, payload, workbook_path.name))
        except OneCImportError as exc:  # report controlled parser refusal as benchmark data
            error = str(exc)

        events: list[dict[str, object]] = []
        ledger: dict[str, dict[str, object]] = {}
        lookup_outcomes: dict[str, str] = {}
        lookups: dict[str, dict[str, object]] = {}
        if import_result is not None and import_result.get("status") == "succeeded":
            ledger = _ledger_rows(repository)
            source_facts = _event_source_facts(repository)
            snapshot = repository.read_catalog_snapshot()
            if snapshot is not None:
                for item in snapshot.items:
                    events.extend(
                        _event_view(item, event, ledger, source_facts.get(event.source_row, {}))
                        for event in item.events
                    )
            events.sort(key=lambda item: int(item["row"]))
            provider = OneCHistoryProvider(repository)
            lookups = {
                query["id"]: _query_outcome(provider, query, events)
                for query in case.get("queries", [])
            }
            lookup_outcomes = {query_id: value["outcome"] for query_id, value in lookups.items()}
        return {
            "id": case["id"],
            "source_sha256": hashlib.sha256(payload).hexdigest(),
            "import_status": "succeeded" if import_result and import_result.get("status") == "succeeded" else "refused",
            "error": error,
            "preview_event_count": (preview or {}).get("summary", {}).get("event_count"),
            "events": events,
            "ledger": ledger,
            "lookup_outcomes": lookup_outcomes,
            "lookups": lookups,
        }


def _compare_case(case: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    expected = case["expected"]
    errors: list[str] = []
    if actual["import_status"] != expected["import_status"]:
        errors.append(f"import_status: expected {expected['import_status']}, got {actual['import_status']}")
    if expected.get("error_contains") and expected["error_contains"] not in (actual["error"] or ""):
        errors.append(f"error: expected text {expected['error_contains']!r}, got {actual['error']!r}")
    if actual["import_status"] == "succeeded":
        actual_events = {event["row"]: event for event in actual["events"]}
        expected_events = {event["row"]: event for event in expected.get("events", [])}
        for source_row, wanted in expected_events.items():
            found = actual_events.get(source_row)
            if found is None:
                errors.append(f"event row {source_row} missing")
                continue
            for field, expected_value in wanted.items():
                if found.get(field) != expected_value:
                    errors.append(f"event row {source_row} {field}: expected {expected_value!r}, got {found.get(field)!r}")
        for source_row in sorted(set(actual_events) - set(expected_events)):
            errors.append(f"unexpected event row {source_row}")
        actual_ledger = actual["ledger"]
        expected_ledger = expected.get("ledger", {})
        for source_row, wanted in expected_ledger.items():
            found = actual_ledger.get(str(source_row))
            if found is None:
                errors.append(f"ledger row {source_row} missing")
                continue
            for field, expected_value in wanted.items():
                if found.get(field) != expected_value:
                    errors.append(f"ledger row {source_row} {field}: expected {expected_value!r}, got {found.get(field)!r}")
        for source_row in sorted(set(actual_ledger) - set(expected_ledger), key=int):
            errors.append(f"unexpected ledger row {source_row}")
        for query_id, expected_outcome in expected.get("lookup_outcomes", {}).items():
            actual_outcome = actual["lookup_outcomes"].get(query_id)
            if actual_outcome != expected_outcome:
                errors.append(f"lookup {query_id}: expected {expected_outcome}, got {actual_outcome}")
        for query_id, expected_offer in expected.get("lookup_offers", {}).items():
            actual_lookup = actual["lookups"].get(query_id, {})
            selected_offer = actual_lookup.get("selected_offer")
            if expected_offer is None:
                if selected_offer is not None:
                    errors.append(f"lookup {query_id} unexpectedly selected an offer: {selected_offer!r}")
                continue
            if selected_offer is None:
                errors.append(f"lookup {query_id} selected offer missing")
                continue
            for field, expected_value in expected_offer.items():
                if selected_offer.get(field) != expected_value:
                    errors.append(
                        f"lookup {query_id} selected offer {field}: expected {expected_value!r}, got {selected_offer.get(field)!r}"
                    )
        for query_id, constraints in expected.get("lookup_candidate_constraints", {}).items():
            candidates = actual["lookups"].get(query_id, {}).get("candidates", [])
            if "count" in constraints and len(candidates) != constraints["count"]:
                errors.append(f"lookup {query_id} candidate count: expected {constraints['count']}, got {len(candidates)}")
            for field, expected_value in constraints.items():
                if field == "count":
                    continue
                actual_value = [candidate.get(field) for candidate in candidates]
                if actual_value != expected_value:
                    errors.append(f"lookup {query_id} candidate {field}: expected {expected_value!r}, got {actual_value!r}")
    return errors


def _case_metrics(case: dict[str, Any], actual: dict[str, Any]) -> dict[str, int]:
    expected = case["expected"]
    actual_events = {event["row"]: event for event in actual["events"]}
    expected_events = {event["row"]: event for event in expected.get("events", [])}
    counts = {
        "false_positive_safe_matches": 0,
        "lost_purchases": sum(row not in actual_events for row in expected_events),
        "wrong_prices": 0,
        "unjustified_refusals": 0,
    }
    for row, wanted in expected_events.items():
        found = actual_events.get(row)
        if found is not None and "effective_price" in wanted and found.get("effective_price") != wanted["effective_price"]:
            counts["wrong_prices"] += 1
    for query_id, wanted in expected.get("lookup_offers", {}).items():
        if wanted is None or "price" not in wanted:
            continue
        selected_offer = actual.get("lookups", {}).get(query_id, {}).get("selected_offer")
        if selected_offer is None or selected_offer.get("price") != wanted["price"]:
            counts["wrong_prices"] += 1
    for query_id, constraints in expected.get("lookup_candidate_constraints", {}).items():
        expected_prices = constraints.get("price")
        if expected_prices is None:
            continue
        candidates = actual.get("lookups", {}).get(query_id, {}).get("candidates", [])
        actual_prices = [candidate.get("price") for candidate in candidates]
        if actual_prices != expected_prices:
            counts["wrong_prices"] += sum(
                index >= len(actual_prices) or actual_prices[index] != price
                for index, price in enumerate(expected_prices)
            )
    for query_id, wanted_outcome in expected.get("lookup_outcomes", {}).items():
        actual_outcome = actual["lookup_outcomes"].get(query_id)
        if actual_outcome == "SAFE_MATCH" and wanted_outcome != "SAFE_MATCH":
            counts["false_positive_safe_matches"] += 1
        if wanted_outcome == "SAFE_MATCH" and actual_outcome != "SAFE_MATCH":
            counts["unjustified_refusals"] += 1
    return counts


def run_benchmark(manifest_path: Path = DEFAULT_MANIFEST) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("base_parser_version") != PARSER_VERSION:
        raise ValueError(
            f"Gold dataset targets parser v{manifest.get('base_parser_version')}, current parser is v{PARSER_VERSION}; update the dataset explicitly."
        )
    cases = manifest["cases"]
    results: list[dict[str, Any]] = []
    metrics = {
        "false_positive_safe_matches": 0,
        "lost_purchases": 0,
        "wrong_prices": 0,
        "unjustified_refusals": 0,
    }
    mismatches = 0
    for case in cases:
        actual = _run_case(case)
        errors = _compare_case(case, actual)
        mismatches += len(errors)
        for name, count in _case_metrics(case, actual).items():
            metrics[name] += count
        results.append({"case_id": case["id"], "tags": case.get("tags", []), "actual": actual, "mismatches": errors})
    return {
        "benchmark_version": manifest["benchmark_version"],
        "base_parser_version": manifest["base_parser_version"],
        "parser_version": PARSER_VERSION,
        "case_count": len(cases),
        "passed_case_count": sum(not result["mismatches"] for result in results),
        "mismatch_count": mismatches,
        "metrics": metrics,
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--compact", action="store_true", help="Print compact JSON")
    args = parser.parse_args()
    report = run_benchmark(args.manifest)
    print(json.dumps(report, ensure_ascii=False, indent=None if args.compact else 2, sort_keys=True))
    return 0 if report["mismatch_count"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
