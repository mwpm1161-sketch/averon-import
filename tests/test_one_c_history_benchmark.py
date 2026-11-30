from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from decimal import Decimal

from scripts.one_c_history_benchmark import (
    DEFAULT_MANIFEST,
    DEFAULT_SUGGESTION_SCHEMA,
    _case_metrics,
    _workbook_bytes,
    run_benchmark,
    validate_qwen_suggestion,
)
from scripts.one_c_history_structure_benchmark import DEFAULT_STRUCTURE_MANIFEST, run_structure_plan_benchmark
from averon_import.services.sourcing.providers.one_c_history import OneCHistoryProvider


def test_offline_gold_benchmark_matches_events_ledger_and_sourcing_outcomes():
    report = run_benchmark()

    assert report["benchmark_version"] == 1
    assert report["base_parser_version"] == report["parser_version"] == 13
    assert report["case_count"] == report["passed_case_count"] == 12
    assert report["mismatch_count"] == 0
    assert report["metrics"] == {
        "false_positive_safe_matches": 0,
        "lost_purchases": 0,
        "wrong_prices": 0,
        "unjustified_refusals": 0,
    }
    assert report["total_case_count"] == 33
    assert report["total_mismatch_count"] == 0

    manifest = json.loads(DEFAULT_MANIFEST.read_text(encoding="utf-8"))
    tags = {tag for case in manifest["cases"] for tag in case["tags"]}
    assert {
        "flat", "grouped", "multi_section", "nested_groups", "unknown_row", "document_conflict", "damaged_document_facts",
        "receipt", "return", "adjustment", "cancellation", "currency_rub", "currency_foreign",
        "currency_missing", "currency_conflict", "vat_gross", "vat_net", "tax_conflict", "unit_conflict",
        "unknown_structure", "manual_mapping_required", "controlled_refusal",
    } <= tags
    assert {
        "flat_receipt_rub_gross", "grouped_two_detail_receipts", "multi_section_reordered_columns",
        "nested_groups_with_subtotal", "unknown_unmapped_note_row",
        "document_line_conflicting_financials", "receipt_return_adjustment_cancellation", "foreign_and_missing_currency",
        "net_price_without_vat", "group_event_unit_currency_tax_conflicts",
    } <= {case["id"] for case in manifest["cases"]}


def test_structure_plan_gold_covers_complex_success_and_adversarial_refusal():
    report = run_structure_plan_benchmark()

    assert report["case_count"] == report["passed_case_count"] == 21
    assert report["mismatch_count"] == 0
    assert report["metrics"] == {
        "false_plan_acceptances": 0,
        "lost_purchases": 0,
        "unexpected_purchases": 0,
        "duplicate_purchases": 0,
        "wrong_prices_or_lineage": 0,
        "unjustified_refusals": 0,
        "snapshot_or_offer_leaks": 0,
    }
    cases = {item["case_id"]: item for item in report["results"]}
    assert cases["merged_multilevel_headers"]["actual"]["events"][0]["event_source_cells"]["reported_unit_price_gross"] == "E3"
    assert [event["source_row"] for event in cases["sequential_reordered_flat_sections"]["actual"]["events"]] == [2, 5]
    assert cases["nested_groups_and_subtotal"]["actual"]["row_roles"]["total"] == 1
    assert cases["payload_fakes_human_confirmation"]["actual"]["status"] == "rejected"
    assert cases["group_event_vat_basis_conflict"]["actual"]["events"][0]["source_facts"]["tax_basis_status"] == "conflict"
    assert cases["group_event_vat_basis_conflict"]["actual"]["events"][0]["financial_price_usable"] is False
    assert cases["plan_mapping_changed_after_confirmation"]["actual"]["status"] == "rejected"
    assert cases["context_not_inherited_across_sections"]["actual"]["status"] == "rejected"
    assert cases["mixed_flat_grouped_sections"]["actual"]["layout_type"] == "mixed"


def test_generated_gold_xlsx_bytes_are_reproducible():
    manifest = json.loads(DEFAULT_MANIFEST.read_text(encoding="utf-8"))
    for case in manifest["cases"]:
        first = _workbook_bytes(case)
        second = _workbook_bytes(case)
        assert hashlib.sha256(first).digest() == hashlib.sha256(second).digest(), case["id"]


def test_structure_benchmark_detects_extra_missing_and_duplicate_events(tmp_path, monkeypatch):
    import scripts.one_c_history_structure_benchmark as structure_benchmark

    manifest = json.loads(structure_benchmark.DEFAULT_STRUCTURE_MANIFEST.read_text(encoding="utf-8"))
    manifest["cases"] = [manifest["cases"][0]]
    manifest["adversarial_cases"] = []
    manifest_path = tmp_path / "one-case-structure-benchmark.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    original = structure_benchmark.recheck_confirmed_interpretation_plan

    for mutation, expected_metric in (
        ("extra", "unexpected_purchases"),
        ("missing", "lost_purchases"),
        ("duplicate", "duplicate_purchases"),
    ):
        def tampered_recheck(*args, _mutation=mutation, **kwargs):
            result = original(*args, **kwargs)
            events = list(result.get("events", []))
            if not events:
                return result
            if _mutation == "extra":
                events.append({**events[0], "source_row": 99})
                result["event_source_rows"] = [*result["event_source_rows"], 99]
            elif _mutation == "missing":
                events.clear()
                result["event_source_rows"] = []
            else:
                events.append(dict(events[0]))
                result["event_source_rows"] = [*result["event_source_rows"], events[0]["source_row"]]
            result["events"] = events
            return result

        monkeypatch.setattr(structure_benchmark, "recheck_confirmed_interpretation_plan", tampered_recheck)
        report = structure_benchmark.run_structure_plan_benchmark(manifest_path)
        assert report["mismatch_count"] > 0, mutation
        assert report["metrics"][expected_metric] == 1, mutation


def test_confirmed_plan_recheck_never_calls_import_or_repository_activation_apis(tmp_path, monkeypatch):
    from averon_import.services.one_c_history.repository import OneCHistoryRepository
    from averon_import.services.one_c_history.service import OneCHistoryImportService
    from scripts.one_c_history_structure_benchmark import _run_case

    manifest = json.loads(DEFAULT_STRUCTURE_MANIFEST.read_text(encoding="utf-8"))
    case = manifest["cases"][1]

    def forbidden(*_args, **_kwargs):
        raise AssertionError("parse-only recheck invoked a persistence or activation API")

    monkeypatch.setattr(OneCHistoryRepository, "_connect", forbidden)
    monkeypatch.setattr(OneCHistoryImportService, "import_confirmed", forbidden)
    result = _run_case(case)["actual"]

    assert result["status"] == "verified_for_human_review"
    assert result["snapshot_created"] is False
    assert result["offer_created"] is False


def test_benchmark_counts_false_safe_lost_price_and_unjustified_refusal_separately():
    case = {"expected": {
        "events": [
            {"row": 2, "effective_price": "10"},
            {"row": 3, "effective_price": "5"},
        ],
        "lookup_outcomes": {"safe_expected": "SAFE_MATCH", "no_match_expected": "NO_MATCH"},
    }}
    actual = {
        "events": [{"row": 2, "effective_price": "11"}],
        "lookup_outcomes": {"safe_expected": "REVIEW", "no_match_expected": "SAFE_MATCH"},
    }

    assert _case_metrics(case, actual) == {
        "false_positive_safe_matches": 1,
        "lost_purchases": 1,
        "wrong_prices": 1,
        "unjustified_refusals": 1,
    }


def test_benchmark_detects_wrong_selected_offer_price_when_snapshot_price_is_correct(monkeypatch):
    original_lookup = OneCHistoryProvider.lookup

    def lookup_with_mutated_offer(self, intent, **kwargs):
        result = original_lookup(self, intent, **kwargs)
        if result.selected_offer is None:
            return result
        wrong_offer = result.selected_offer.model_copy(update={"price": Decimal("999")})
        return replace(result, selected_offer=wrong_offer)

    monkeypatch.setattr(OneCHistoryProvider, "lookup", lookup_with_mutated_offer)
    report = run_benchmark()

    assert report["mismatch_count"] > 0
    assert report["metrics"]["wrong_prices"] >= 5
    flat = next(result["actual"] for result in report["results"] if result["case_id"] == "flat_receipt_rub_gross")
    assert flat["lookup_outcomes"]["flat"] == "SAFE_MATCH"
    assert flat["events"][0]["effective_price"] == "10"
    assert flat["lookups"]["flat"]["selected_offer"]["price"] == "999"
    assert flat["lookups"]["flat"]["selected_offer"]["currency"] == "RUB"
    assert flat["lookups"]["flat"]["selected_offer"]["selected_event_row"] == 2
    flat_case = next(result for result in report["results"] if result["case_id"] == "flat_receipt_rub_gross")
    assert any("selected offer price" in error for error in flat_case["mismatches"])


def test_qwen_suggestion_schema_is_review_only_and_rejects_financial_overrides():
    schema = json.loads(DEFAULT_SUGGESTION_SCHEMA.read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False
    assert schema["properties"]["requires_human_review"] == {"const": True}
    assert "price" not in schema["properties"]
    assert "price_usable" not in schema["properties"]
    assert "ledger_status" not in schema["properties"]

    suggestion = {
        "format_version": "one_c_qwen_suggestion_v1",
        "source_sha256": "a" * 64,
        "sheet_name": "TDSheet",
        "source_row": 12,
        "evidence_cell_refs": ["A12", "B12"],
        "proposed_role": "event",
        "proposed_field_mappings": [{"field": "item_name", "column_index": 2}],
        "confidence": 0.8,
        "rationale_code": "mapped_detail_row",
        "requires_human_review": True,
    }
    assert validate_qwen_suggestion(suggestion)

    assert not validate_qwen_suggestion({**suggestion, "price": "0.01"})
    assert not validate_qwen_suggestion({**suggestion, "price_usable": True})
    assert not validate_qwen_suggestion({**suggestion, "source_edit": {"A12": "new value"}})
    assert not validate_qwen_suggestion({**suggestion, "ledger_status": "interpreted"})
    assert not validate_qwen_suggestion({**suggestion, "requires_human_review": False})
    assert not validate_qwen_suggestion({**suggestion, "proposed_field_mappings": [{"field": "price", "column_index": 6}]})
