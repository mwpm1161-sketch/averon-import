"""Offline gold benchmark for P4.3 workbook interpretation plans."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from averon_import.services.one_c_history.xlsx_import import PARSER_VERSION
from averon_import.services.one_c_history.structure_plan import (
    PLAN_FORMAT_VERSION,
    PLAN_ROLE_RULES,
    PLAN_SCHEMA_VERSION,
    interpretation_plan_sha256,
)
from scripts.one_c_history_benchmark import _workbook_bytes
from scripts.one_c_history_qwen_suggestion import (
    inspect_workbook_interpretation_plan,
    recheck_confirmed_interpretation_plan,
)


DEFAULT_STRUCTURE_MANIFEST = ROOT / "tests" / "data" / "one_c_history_benchmark" / "structure_plan_v2.json"


def _column_name(column: int) -> str:
    result = ""
    while column:
        column, remainder = divmod(column - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _candidate(case: dict[str, Any], source_bytes: bytes) -> dict[str, Any]:
    sheet_spec = case["workbook"]["sheets"][0]
    sheet_width = max((len(row) for row in sheet_spec["grid"]), default=0)
    regions: list[dict[str, Any]] = []
    for template in case["regions"]:
        group_rows = list(template["group_header_rows"])
        event_rows = list(template["event_header_rows"])

        def materialize(mapping: dict[str, int], evidence_row: int) -> list[dict[str, Any]]:
            return [
                {
                    "field": field,
                    "column_index": column,
                    "evidence_cell_refs": [f"{_column_name(column)}{evidence_row}"],
                }
                for field, column in mapping.items()
            ]

        regions.append({
            "region_id": template["region_id"],
            "start_row": template["start_row"],
            "end_row": template["end_row"],
            "start_column": 1,
            "end_column": sheet_width,
            "layout_type": template["layout_type"],
            "group_header_rows": group_rows,
            "event_header_rows": event_rows,
            "group_field_mappings": materialize(template["group_fields"], group_rows[-1]) if group_rows else [],
            "event_field_mappings": materialize(template["event_fields"], event_rows[-1]),
        })
    return {
        "format_version": PLAN_FORMAT_VERSION,
        "schema_version": PLAN_SCHEMA_VERSION,
        "source_sha256": hashlib.sha256(source_bytes).hexdigest(),
        "parser_version": PARSER_VERSION,
        "sheet_name": sheet_spec["name"],
        "scope": "selected_sheet_all_rows",
        "role_rules": list(PLAN_ROLE_RULES),
        "regions": regions,
    }


def _expected_cell_refs(case: dict[str, Any], row_number: int, mapping_name: str) -> dict[str, str]:
    region = next(
        region for region in case["regions"]
        if region["start_row"] <= row_number <= region["end_row"]
    )
    row = case["workbook"]["sheets"][0]["grid"][row_number - 1]
    mapping = region["event_fields"] if mapping_name == "event_fields" else region["group_fields"]
    return {
        field: f"{_column_name(column)}{row_number}"
        for field, column in mapping.items()
        if column <= len(row) and row[column - 1] is not None and str(row[column - 1]).strip()
    }


def _run_case(case: dict[str, Any]) -> dict[str, Any]:
    case = copy.deepcopy(case)
    mutation = case.get("mutation")
    confirmed_plan_digest = None
    if mutation == "uncovered_purchase":
        sheet = case["workbook"]["sheets"][0]
        hidden = ["HIDDEN-1", "Скрытая закупка", "шт", 1, 5, 5, "2026-02-01", "Поступление товаров и услуг", "Скрытая №1", "Поставщик", "RUB"]
        sheet["grid"].insert(0, hidden)
        case["regions"][0]["start_row"] += 1
        case["regions"][0]["end_row"] += 1
        case["regions"][0]["event_header_rows"] = [row + 1 for row in case["regions"][0]["event_header_rows"]]
    elif mutation == "group_tax_conflict":
        sheet = case["workbook"]["sheets"][0]
        for row in sheet["grid"]:
            row.append(None)
        sheet["grid"][0][9] = "Ставка НДС"
        sheet["grid"][1][9] = "Ставка НДС"
        sheet["grid"][4][9] = "Без НДС"
        region = case["regions"][0]
        region["group_fields"]["vat_rate"] = 10
        region["event_fields"]["vat_rate"] = 10
        region["end_row"] = len(sheet["grid"])
    if mutation == "side_table":
        grid = case["workbook"]["sheets"][0]["grid"]
        grid[0].append("Вторая таблица")
        if len(grid) > 1:
            grid[1].append("Скрытая закупка")
    payload = _workbook_bytes(case)
    with tempfile.TemporaryDirectory(prefix="one-c-plan-benchmark-") as directory:
        workbook_path = Path(directory) / f"{case['id']}.xlsx"
        workbook_path.write_bytes(payload)
        plan = _candidate(case, payload)
        if mutation == "fake_confirmation":
            plan["human_confirmed"] = True
        elif mutation == "source_hash":
            plan["source_sha256"] = "0" * 64
        elif mutation == "tail_gap":
            plan["regions"][-1]["end_row"] -= 1
        elif mutation == "field_conflict":
            event_fields = plan["regions"][0]["event_field_mappings"]
            name = next(value for value in event_fields if value["field"] == "item_name")
            price = next(value for value in event_fields if value["field"] == "reported_unit_price_gross")
            name["column_index"], price["column_index"] = price["column_index"], name["column_index"]
            name["evidence_cell_refs"], price["evidence_cell_refs"] = price["evidence_cell_refs"], name["evidence_cell_refs"]
        elif mutation == "too_many_regions":
            plan["regions"] = [copy.deepcopy(plan["regions"][0]) for _ in range(17)]
        elif mutation == "overlapping_regions":
            duplicate = copy.deepcopy(plan["regions"][0])
            duplicate["region_id"] = "overlap"
            plan["regions"].append(duplicate)
        elif mutation == "plan_tampered_after_confirmation":
            confirmed_plan_digest = interpretation_plan_sha256(plan)
            item_code = next(item for item in plan["regions"][0]["event_field_mappings"] if item["field"] == "item_code")
            counterparty = next(item for item in plan["regions"][0]["event_field_mappings"] if item["field"] == "counterparty")
            item_code["column_index"], counterparty["column_index"] = counterparty["column_index"], item_code["column_index"]
            item_code["evidence_cell_refs"], counterparty["evidence_cell_refs"] = counterparty["evidence_cell_refs"], item_code["evidence_cell_refs"]
        elif mutation == "hidden_purchase_as_service":
            plan["row_role_overrides"] = {"2": "service"}
        elif mutation == "financial_value_substitution":
            plan["financial_values"] = {"reported_unit_price_gross": "0.01"}
        elif mutation == "oversized_payload":
            plan["untrusted_extra"] = "x" * (256 * 1024)
        elif mutation == "missing_group_after_section":
            case["workbook"]["sheets"][0]["grid"][6] = [None] * len(case["workbook"]["sheets"][0]["grid"][6])
            payload = _workbook_bytes(case)
            workbook_path.write_bytes(payload)
            plan = _candidate(case, payload)
        # This mutation adds the contradictory group-level tax evidence before
        # the candidate is constructed, so the parser still reads only source cells.
        if mutation == "group_tax_conflict":
            plan = _candidate(case, payload)
        candidate = inspect_workbook_interpretation_plan(workbook_path, plan)
        expected_status = case["expected"]["status"]
        if candidate["status"] == "candidate_verified_for_human_confirmation":
            digest = confirmed_plan_digest or interpretation_plan_sha256(plan)
            assert digest is not None
            actual = recheck_confirmed_interpretation_plan(
                workbook_path,
                plan,
                confirmed_source_sha256=plan["source_sha256"],
                confirmed_plan_sha256=digest,
            )
        else:
            actual = candidate

        errors: list[str] = []
        if actual.get("status") != expected_status:
            errors.append(f"status expected {expected_status}, got {actual.get('status')}")
        expected = case["expected"]
        actual_events = actual.get("events", [])
        expected_events = expected.get("events", [])
        actual_rows = [event.get("source_row") for event in actual_events]
        expected_rows = [wanted["row"] for wanted in expected_events]
        if (actual_rows or expected_rows) and actual_rows != expected_rows:
            errors.append(f"event rows expected exactly {expected_rows}, got {actual_rows}")
        if (actual_rows or expected_rows) and actual.get("event_source_rows") != expected_rows:
            errors.append(
                f"event source-row lineage expected exactly {expected_rows}, got {actual.get('event_source_rows')}"
            )
        actual_by_row: dict[int, list[dict[str, Any]]] = {}
        for event in actual_events:
            actual_by_row.setdefault(event.get("source_row"), []).append(event)
        for wanted in expected_events:
            found_rows = actual_by_row.get(wanted["row"], [])
            if not found_rows:
                errors.append(f"event row {wanted['row']} missing")
                continue
            found = found_rows[0]
            checks = {
                "item_name": "item_name",
                "quantity": "quantity",
                "reported_unit_price": "reported_unit_price",
                "effective_unit_price": "effective_unit_price",
                "price_usable": "price_usable",
                "financial_price_usable": "financial_price_usable",
                "item_code": "item_code",
                "raw_unit": "raw_unit",
                "amount": "amount",
                "currency_code": "currency_code",
                "operation_kind": "operation_kind",
                "operation_status": "operation_status",
            }
            for expected_key, actual_key in checks.items():
                if expected_key in wanted and found.get(actual_key) != wanted[expected_key]:
                    errors.append(f"event row {wanted['row']} {actual_key} mismatch")
            if (
                wanted.get("tax_basis_status") is not None
                and found.get("source_facts", {}).get("tax_basis_status") != wanted["tax_basis_status"]
            ):
                errors.append(f"event row {wanted['row']} tax basis status mismatch")
            if wanted.get("price_cell"):
                if found.get("event_source_cells", {}).get("reported_unit_price_gross") != wanted["price_cell"]:
                    errors.append(f"event row {wanted['row']} price source cell mismatch")
            if wanted.get("group_row") is not None and found.get("group_source_row") != wanted["group_row"]:
                errors.append(f"event row {wanted['row']} group source row mismatch")
            expected_region = next(
                region["region_id"] for region in case["regions"]
                if region["start_row"] <= wanted["row"] <= region["end_row"]
            )
            if found.get("region_id") != expected.get("region_id", expected_region):
                errors.append(f"event row {wanted['row']} section identity mismatch")
            expected_event_cells = _expected_cell_refs(case, wanted["row"], "event_fields")
            if found.get("event_source_cells") != expected.get("event_source_cells", {}).get(
                str(wanted["row"]), expected_event_cells,
            ):
                errors.append(f"event row {wanted['row']} event source-cell lineage mismatch")
            group_row = wanted.get("group_row")
            expected_group_cells = (
                _expected_cell_refs(case, group_row, "group_fields") if group_row is not None else {}
            )
            if found.get("group_source_cells") != expected.get("group_source_cells", {}).get(
                str(wanted["row"]), expected_group_cells,
            ):
                errors.append(f"event row {wanted['row']} group source-cell lineage mismatch")
        if expected_status == "verified_for_human_review" and actual.get("status") == "verified_for_human_review":
            expected_roles = {int(row): role for row, role in expected.get("ledger_roles", {}).items()}
            actual_ledger = actual.get("row_ledger", [])
            actual_role_map = {entry["source_row"]: entry["role"] for entry in actual_ledger}
            actual_ledger_rows = [entry["source_row"] for entry in actual_ledger]
            significant_rows = [
                index for index, row in enumerate(case["workbook"]["sheets"][0]["grid"], start=1)
                if any(value is not None and str(value).strip() for value in row)
            ]
            if actual_ledger_rows != significant_rows:
                errors.append(f"row ledger coverage expected {significant_rows}, got {actual_ledger_rows}")
            if expected_roles and actual_role_map != expected_roles:
                errors.append(f"ledger roles expected exactly {expected_roles}, got {actual_role_map}")
        if expected_status == "verified_for_human_review":
            if actual.get("activation_performed") is not False or actual.get("snapshot_created") is not False:
                errors.append("parse-only workflow created or activated a snapshot")
            if actual.get("offer_created") is not False:
                errors.append("parse-only workflow created an Offer")
        elif actual.get("activation_performed") is True or actual.get("snapshot_created") is True or actual.get("offer_created") is True:
            errors.append("rejected plan created or activated a sourcing object")
        if expected_status == "verified_for_human_review" and actual.get("status") == "verified_for_human_review":
            repeated = recheck_confirmed_interpretation_plan(
                workbook_path,
                plan,
                confirmed_source_sha256=plan["source_sha256"],
                confirmed_plan_sha256=confirmed_plan_digest or interpretation_plan_sha256(plan),
            )
            stable_keys = (
                "events", "event_source_rows", "row_ledger", "row_ledger_sha256",
                "interpretation_sha256", "plan_sha256",
            )
            if any(actual.get(key) != repeated.get(key) for key in stable_keys):
                errors.append("deterministic recheck did not reproduce events, lineage, and ledger hashes")
        return {
            "case_id": case["id"],
            "tags": case.get("tags", []),
            "source_sha256": hashlib.sha256(payload).hexdigest(),
            "plan_sha256": interpretation_plan_sha256(plan),
            "actual": actual,
            "mismatches": errors,
        }


def run_structure_plan_benchmark(manifest_path: Path = DEFAULT_STRUCTURE_MANIFEST) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("benchmark_version") != 2:
        raise ValueError("Unsupported structure-plan gold dataset version")
    cases = list(manifest["cases"])
    positive_by_id = {case["id"]: case for case in cases}
    for attack in manifest.get("adversarial_cases", []):
        template = positive_by_id.get(attack.get("template_case"))
        if template is None:
            raise ValueError(f"Unknown adversarial template case: {attack.get('template_case')}")
        cases.append({
            **copy.deepcopy(template),
            "id": attack["id"],
            "tags": ["adversarial", attack["mutation"]],
            "mutation": attack["mutation"],
            "expected": attack["expected"],
        })
    results = [_run_case(case) for case in cases]
    metrics = {
        "false_plan_acceptances": 0,
        "lost_purchases": 0,
        "unexpected_purchases": 0,
        "duplicate_purchases": 0,
        "wrong_prices_or_lineage": 0,
        "unjustified_refusals": 0,
        "snapshot_or_offer_leaks": 0,
    }
    by_id = {result["case_id"]: result for result in results}
    for case in cases:
        actual = by_id[case["id"]]["actual"]
        expected = case["expected"]
        if expected["status"] != "verified_for_human_review" and actual.get("status") == "verified_for_human_review":
            metrics["false_plan_acceptances"] += 1
        if expected["status"] == "verified_for_human_review":
            actual_rows = [event.get("source_row") for event in actual.get("events", [])]
            expected_rows = [event["row"] for event in expected.get("events", [])]
            actual_counts = {row: actual_rows.count(row) for row in set(actual_rows)}
            expected_counts = {row: expected_rows.count(row) for row in set(expected_rows)}
            metrics["lost_purchases"] += sum(
                max(0, count - actual_counts.get(row, 0)) for row, count in expected_counts.items()
            )
            metrics["unexpected_purchases"] += sum(
                count for row, count in actual_counts.items() if row not in expected_counts
            )
            metrics["duplicate_purchases"] += sum(max(0, count - 1) for count in actual_counts.values())
            if actual.get("status") != "verified_for_human_review":
                metrics["unjustified_refusals"] += 1
            price_or_lineage_mismatch = any(
                "price" in mismatch or "lineage" in mismatch or "section identity" in mismatch
                for mismatch in by_id[case["id"]]["mismatches"]
            )
            for wanted in expected.get("events", []):
                found = next((event for event in actual.get("events", []) if event.get("source_row") == wanted["row"]), None)
                if found is not None and (
                    found.get("effective_unit_price") != wanted.get("effective_unit_price", found.get("effective_unit_price"))
                    or found.get("price_usable") != wanted.get("price_usable", found.get("price_usable"))
                    or found.get("financial_price_usable") != wanted.get("financial_price_usable", found.get("financial_price_usable"))
                    or found.get("source_facts", {}).get("tax_basis_status") != wanted.get(
                        "tax_basis_status", found.get("source_facts", {}).get("tax_basis_status")
                    )
                    or wanted.get("price_cell") and found.get("event_source_cells", {}).get("reported_unit_price_gross") != wanted["price_cell"]
                ):
                    price_or_lineage_mismatch = True
            metrics["wrong_prices_or_lineage"] += int(price_or_lineage_mismatch)
        if actual.get("activation_performed") is True or actual.get("snapshot_created") is True or actual.get("offer_created") is True:
            metrics["snapshot_or_offer_leaks"] += 1
    mismatch_count = sum(len(result["mismatches"]) for result in results)
    return {
        "benchmark_version": manifest["benchmark_version"],
        "schema_version": PLAN_SCHEMA_VERSION,
        "parser_version": PARSER_VERSION,
        "case_count": len(results),
        "passed_case_count": sum(not result["mismatches"] for result in results),
        "mismatch_count": mismatch_count,
        "metrics": metrics,
        "results": results,
    }
