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
        actual_by_row = {event["source_row"]: event for event in actual_events}
        for wanted in expected_events:
            found = actual_by_row.get(wanted["row"])
            if found is None:
                errors.append(f"event row {wanted['row']} missing")
                continue
            checks = {
                "item_name": "item_name",
                "quantity": "quantity",
                "reported_unit_price": "reported_unit_price",
                "effective_unit_price": "effective_unit_price",
                "price_usable": "price_usable",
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
        for row_number, role in expected.get("ledger_roles", {}).items():
            found = next((entry for entry in actual.get("row_ledger", []) if entry["source_row"] == int(row_number)), None)
            if found is None or found["role"] != role:
                errors.append(f"ledger row {row_number} role mismatch")
        if expected_status == "verified_for_human_review":
            if actual.get("activation_performed") is not False or actual.get("snapshot_created") is not False:
                errors.append("parse-only workflow created or activated a snapshot")
            if actual.get("offer_created") is not False:
                errors.append("parse-only workflow created an Offer")
        elif actual.get("activation_performed") is True or actual.get("snapshot_created") is True or actual.get("offer_created") is True:
            errors.append("rejected plan created or activated a sourcing object")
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
            actual_rows = {event.get("source_row") for event in actual.get("events", [])}
            expected_rows = {event["row"] for event in expected.get("events", [])}
            metrics["lost_purchases"] += len(expected_rows - actual_rows)
            if actual.get("status") != "verified_for_human_review":
                metrics["unjustified_refusals"] += 1
            for wanted in expected.get("events", []):
                found = next((event for event in actual.get("events", []) if event.get("source_row") == wanted["row"]), None)
                if found is not None and (
                    found.get("effective_unit_price") != wanted.get("effective_unit_price", found.get("effective_unit_price"))
                    or found.get("price_usable") != wanted.get("price_usable", found.get("price_usable"))
                    or found.get("source_facts", {}).get("tax_basis_status") != wanted.get(
                        "tax_basis_status", found.get("source_facts", {}).get("tax_basis_status")
                    )
                    or wanted.get("price_cell") and found.get("event_source_cells", {}).get("reported_unit_price_gross") != wanted["price_cell"]
                ):
                    metrics["wrong_prices_or_lineage"] += 1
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
