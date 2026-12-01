from __future__ import annotations

import asyncio
import io
import json
import math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import types
import urllib.error
import urllib.request

import pytest

from averon_import.services.one_c_history.repository import OneCHistoryRepository
from averon_import.services.one_c_history.service import OneCHistoryImportService
from scripts.one_c_history_qwen_trial import (
    CONFIRMATION_TOKEN,
    EXPECTED,
    FakeTrialProvider,
    PhysicalRequestGuard,
    TrialStop,
    _acquire_machine_lock,
    _collect_provider_diagnostics,
    _fake_response,
    _quality_section,
    _run_case,
    build_preflight,
    run_live,
)


def _env(**updates: str) -> dict[str, str]:
    env = {
        "AVERON_QWEN_TRIAL_CONFIRM": CONFIRMATION_TOKEN,
        "AVERON_QWEN_TRIAL_API_KEY": "fake-trial-key",
        "AVERON_QWEN_TRIAL_MODEL": "gpt://folder/qwen/test",
        "AVERON_QWEN_TRIAL_BASE_URL": "https://ai.example/v1",
        "AVERON_QWEN_TRIAL_SECONDS": "600",
        "AVERON_QWEN_TRIAL_KEY_LIMIT_RUB": "1000",
        "AVERON_QWEN_TRIAL_SPENT_RUB": "0",
        "AVERON_QWEN_TRIAL_PRICE_IN_RUB_PER_1K": "1",
        "AVERON_QWEN_TRIAL_PRICE_OUT_RUB_PER_1K": "1",
    }
    env.update(updates)
    return env


@pytest.mark.parametrize(
    "name,value",
    [
        ("AVERON_QWEN_TRIAL_KEY_LIMIT_RUB", "NaN"),
        ("AVERON_QWEN_TRIAL_KEY_LIMIT_RUB", "Infinity"),
        ("AVERON_QWEN_TRIAL_KEY_LIMIT_RUB", "-Infinity"),
        ("AVERON_QWEN_TRIAL_SPENT_RUB", "nan"),
        ("AVERON_QWEN_TRIAL_PRICE_IN_RUB_PER_1K", "inf"),
        ("AVERON_QWEN_TRIAL_PRICE_OUT_RUB_PER_1K", "-Infinity"),
    ],
)
def test_preflight_rejects_non_finite_money_values(name, value):
    preflight = build_preflight(environ=_env(**{name: value}), allow_real_provider=True)
    assert preflight["ok"] is False
    assert any("invalid" in blocker or "missing" in blocker for blocker in preflight["blockers"])
    assert preflight["worst_case_cost_rub"] is None or preflight["remaining_rub"] is None


@pytest.mark.parametrize(
    "updates",
    [
        {"AVERON_QWEN_TRIAL_KEY_LIMIT_RUB": "0"},
        {"AVERON_QWEN_TRIAL_KEY_LIMIT_RUB": "-1"},
        {"AVERON_QWEN_TRIAL_PRICE_IN_RUB_PER_1K": "0"},
        {"AVERON_QWEN_TRIAL_PRICE_OUT_RUB_PER_1K": "0"},
        {"AVERON_QWEN_TRIAL_PRICE_IN_RUB_PER_1K": ""},
        {"AVERON_QWEN_TRIAL_SPENT_RUB": ""},
        {"AVERON_QWEN_TRIAL_SECONDS": "NaN"},
    ],
)
def test_preflight_rejects_incomplete_or_invalid_money_envelope(updates):
    preflight = build_preflight(environ=_env(**updates), allow_real_provider=True)
    assert preflight["ok"] is False
    assert preflight["blockers"]


def test_preflight_uses_conservative_rounding_of_the_worst_case():
    base = build_preflight(environ=_env(), allow_real_provider=True)
    assert base["ok"] is True
    worst = base["worst_case_cost_rub"]
    assert worst > 0

    below = build_preflight(
        environ=_env(AVERON_QWEN_TRIAL_KEY_LIMIT_RUB=str(worst - 0.000001)),
        allow_real_provider=True,
    )
    assert below["ok"] is False
    assert "worst_case_cost_exceeds_external_remaining_limit" in below["blockers"]

    exact = build_preflight(
        environ=_env(AVERON_QWEN_TRIAL_KEY_LIMIT_RUB=str(worst)),
        allow_real_provider=True,
    )
    assert exact["ok"] is True


def _service(tmp_path: Path) -> OneCHistoryImportService:
    service = OneCHistoryImportService(OneCHistoryRepository(tmp_path / "data"))
    service.temp_root = tmp_path / "temp"
    service.temp_root.mkdir(parents=True, exist_ok=True)
    service.structure_ai_enabled = True
    return service


def test_trial_stops_before_confirmation_when_proposal_differs(tmp_path, monkeypatch):
    response = _fake_response("B_grouped_reordered", "")
    # A semantic error that the structural validator still accepts: swap the
    # quantity and unit-price columns inside the first region.
    mappings = {
        item["field"]: item for item in response["regions"][0]["event_field_mappings"]
    }
    quantity = mappings["quantity"]
    price = mappings["reported_unit_price_gross"]
    quantity["column_index"], price["column_index"] = price["column_index"], quantity["column_index"]
    quantity["evidence_cell_refs"], price["evidence_cell_refs"] = (
        price["evidence_cell_refs"], quantity["evidence_cell_refs"],
    )
    provider = FakeTrialProvider(
        {"B_grouped_reordered": response}, case_ids=["B_grouped_reordered"],
    )
    service = _service(tmp_path)
    service.structure_ai_provider_factory = lambda: provider

    calls = {"confirm": 0, "import": 0}
    original_confirm = OneCHistoryImportService.confirm_structure_plan
    original_import = OneCHistoryImportService.import_confirmed

    async def confirm(self, *args, **kwargs):
        calls["confirm"] += 1
        return await original_confirm(self, *args, **kwargs)

    async def import_confirmed(self, *args, **kwargs):
        calls["import"] += 1
        return await original_import(self, *args, **kwargs)

    monkeypatch.setattr(OneCHistoryImportService, "confirm_structure_plan", confirm)
    monkeypatch.setattr(OneCHistoryImportService, "import_confirmed", import_confirmed)

    actual = asyncio.run(_run_case(service, "B_grouped_reordered"))

    assert calls == {"confirm": 0, "import": 0}
    assert service.repository.active_metadata() is None
    assert actual["proposal_matched"] is False
    assert actual["outcome"] == "failed"


def test_trial_never_confirms_or_imports_an_accepted_candidate_for_c(tmp_path, monkeypatch):
    service = _service(tmp_path)

    async def accepted(*args, **kwargs):
        return {
            "status": "candidate_verified_for_human_confirmation",
            "reasons": [],
            "source_sha256": "a" * 64,
            "plan_sha256": "b" * 64,
        }

    monkeypatch.setattr(OneCHistoryImportService, "analyze_structure_with_ai", accepted)

    calls = {"confirm": 0, "import": 0}
    original_confirm = OneCHistoryImportService.confirm_structure_plan
    original_import = OneCHistoryImportService.import_confirmed

    async def confirm(self, *args, **kwargs):
        calls["confirm"] += 1
        return await original_confirm(self, *args, **kwargs)

    async def import_confirmed(self, *args, **kwargs):
        calls["import"] += 1
        return await original_import(self, *args, **kwargs)

    monkeypatch.setattr(OneCHistoryImportService, "confirm_structure_plan", confirm)
    monkeypatch.setattr(OneCHistoryImportService, "import_confirmed", import_confirmed)

    actual = asyncio.run(_run_case(service, "C_ambiguous_summary"))

    assert calls == {"confirm": 0, "import": 0}
    assert service.repository.active_metadata() is None
    assert actual["outcome"] == "failed"
    assert actual["analysis_status"] == "candidate_verified_for_human_confirmation"


def test_quality_never_treats_missing_cases_as_success():
    quality = _quality_section({"cases": {}})
    assert quality["overall_status"] == "not_run"
    assert quality["B_deterministic_import_matched_frozen_events"] is not True
    assert quality["C_snapshot_activation_allowed"] is not True
    assert quality["C_proposal_safely_rejected"] is not True


def test_quality_does_not_mistake_previous_history_for_c_activation():
    quality = _quality_section({
        "cases": {
            "C_ambiguous_summary": {
                "case_id": "C_ambiguous_summary",
                "outcome": "passed",
                "analysis_status": "rejected",
                "snapshot_unchanged": True,
                "snapshot_events": [{"source_row": 4}, {"source_row": 8}],
                "confirmed": None,
                "imported": None,
            },
        },
    })
    assert quality["C_snapshot_activation_allowed"] is False
    assert quality["C_previous_snapshot_unchanged"] is True

def test_guard_refuses_http_redirects_without_following_them():
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            hits.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        def log_message(self, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/chat/completions"
        guard = PhysicalRequestGuard(
            allowed_url=url, allowed_model="m", max_output_tokens=8, seconds=5,
        )
        request = urllib.request.Request(
            url, data=json.dumps({"model": "m", "max_tokens": 1}).encode("utf-8"),
        )
        with guard, pytest.raises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request, timeout=2)
        assert raised.value.code in {301, 302, 303, 307, 308}
        assert hits == ["/chat/completions"], "the redirect target must never be requested"
        assert len(guard.records) == 1
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("url_suffix", "body", "reason"),
    [
        ("/other", {"model": "m", "max_tokens": 1}, "endpoint_mismatch"),
        ("/chat/completions", {"model": "other", "max_tokens": 1}, "model_mismatch"),
        ("/chat/completions", {"model": "m", "max_tokens": 999}, "output_token_cap_exceeded"),
        ("/chat/completions", {"model": "m"}, "output_token_cap_exceeded"),
    ],
)
def test_guard_rejects_endpoint_model_and_output_token_mismatch(url_suffix, body, reason):
    calls = []

    def transport(request, *args, **kwargs):
        calls.append(request)
        raise AssertionError("must not reach the transport")

    url = "https://ai.example/v1/chat/completions"
    guard = PhysicalRequestGuard(
        transport=transport, allowed_url=url, allowed_model="m", max_output_tokens=8,
    )
    request = urllib.request.Request(
        "https://ai.example/v1" + url_suffix,
        data=json.dumps(body).encode("utf-8"),
    )
    with guard, pytest.raises(TrialStop):
        urllib.request.urlopen(request, timeout=2)
    assert guard.stopped_reason == reason
    assert guard.records == []
    assert calls == []


def test_machine_lock_is_shared_across_output_directories(tmp_path, monkeypatch):
    for name, value in _env().items():
        monkeypatch.setenv(name, value)
    state_dir = tmp_path / "state"
    lock = _acquire_machine_lock(state_dir)
    try:
        original = urllib.request.urlopen
        first = run_live(out_dir=tmp_path / "out-a", allow_real_provider=True, state_dir=state_dir)
        second = run_live(out_dir=tmp_path / "out-b", allow_real_provider=True, state_dir=state_dir)
        assert first.report["blocked"] is True
        assert second.report["blocked"] is True
        assert first.failures == second.failures == ["another_live_trial_is_running"]
        assert urllib.request.urlopen is original
    finally:
        lock.unlink(missing_ok=True)


def test_completed_paid_trial_requires_a_new_confirmation(tmp_path, monkeypatch):
    for name, value in _env().items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AVERON_QWEN_TRIAL_REPEAT_CONFIRM", raising=False)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "completed.json").write_text('{"physical_requests": 2}', encoding="utf-8")
    original = urllib.request.urlopen
    run = run_live(out_dir=tmp_path / "out", allow_real_provider=True, state_dir=state_dir)
    assert run.report["blocked"] is True
    assert run.failures == ["previous_paid_trial_requires_repeat_confirmation"]
    assert urllib.request.urlopen is original


def test_provider_diagnostics_are_per_instance_and_never_include_secrets():
    class Provider:
        def __init__(self, diagnostics):
            self.last_call_diagnostics = diagnostics

    def instance(case_id, diagnostics):
        return {"case_id": case_id, "provider": Provider(diagnostics)}

    report = _collect_provider_diagnostics([
        instance("B_grouped_reordered", {
            "http_status": 200, "latency_ms": 12.5, "usage": {"total_tokens": 42},
            "authorization": "Bearer secret", "api_key": "secret",
        }),
        instance("C_ambiguous_summary", {"error_category": "response_error"}),
    ])
    assert [item["case_id"] for item in report] == ["B_grouped_reordered", "C_ambiguous_summary"]
    assert report[0]["usage_available"] is True
    assert report[1]["usage_available"] is False
    serialized = json.dumps(report)
    assert "secret" not in serialized and "authorization" not in serialized


def test_rehearsal_launcher_rejects_real_and_non_empty_data_dirs(tmp_path):
    from scripts.qwen_trial_app import RehearsalSafetyError, prepare_rehearsal_data_dir

    created = prepare_rehearsal_data_dir(None)
    assert created.is_dir()
    assert created.name.startswith("averon-p4-6-browser-")

    non_empty = tmp_path / "non-empty"
    non_empty.mkdir()
    (non_empty / "auth").mkdir()
    with pytest.raises(RehearsalSafetyError):
        prepare_rehearsal_data_dir(non_empty)

    with pytest.raises(RehearsalSafetyError):
        prepare_rehearsal_data_dir(Path(__file__).resolve().parents[1])


def test_rehearsal_launcher_requires_loopback_and_preserves_existing_accounts(tmp_path):
    from averon_import.services.account_auth import AccountRepository, verify_password
    from scripts.qwen_trial_app import (
        RehearsalSafetyError,
        prepare_admin,
        validate_loopback_host,
    )

    assert validate_loopback_host("127.0.0.1") == "127.0.0.1"
    for host in ("0.0.0.0", "192.168.1.10", "example.com", "::"):
        with pytest.raises(RehearsalSafetyError):
            validate_loopback_host(host)

    data_dir = tmp_path / "fresh"
    data_dir.mkdir()
    prepare_admin(data_dir, "trial-admin", "First-Pass-1")
    repository = AccountRepository(data_dir / "auth")
    existing = repository.get_auth_user("trial-admin")
    assert existing is not None
    with pytest.raises(RehearsalSafetyError):
        prepare_admin(data_dir, "trial-admin", "Second-Pass-2")
    unchanged = repository.get_auth_user("trial-admin")
    assert unchanged["password_hash"] == existing["password_hash"]
    assert verify_password("First-Pass-1", unchanged["password_hash"])


def test_rehearsal_network_guard_blocks_external_hosts_only():
    from scripts.qwen_trial_app import RehearsalSafetyError, install_loopback_only_network

    calls = []

    def fake_urlopen(request, *args, **kwargs):
        calls.append(request)
        return "ok"

    target = types.SimpleNamespace(urlopen=fake_urlopen)
    install_loopback_only_network(target)
    assert target.urlopen(urllib.request.Request("http://127.0.0.1:8765/api/health")) == "ok"
    with pytest.raises(RehearsalSafetyError):
        target.urlopen(urllib.request.Request("https://ai.api.cloud.yandex.net/v1/chat/completions"))
    assert len(calls) == 1

def test_budget_exhaustion_on_first_ai_document_stops_the_trial():
    from scripts.one_c_history_qwen_trial import (
        MAX_PHYSICAL_REQUESTS,
        PhysicalRequestGuard,
        _run_trial,
    )

    class ExhaustingProvider:
        configured = True
        key = "fake-yandex"
        model = "fake-qwen-structural"

        def complete(self, messages, **kwargs):
            for _ in range(MAX_PHYSICAL_REQUESTS + 1):
                request = urllib.request.Request(
                    "https://ai.example/v1/chat/completions",
                    data=json.dumps({"model": self.model, "max_tokens": 1}).encode("utf-8"),
                )
                urllib.request.urlopen(request, timeout=2)
            return "{}"

    guard = PhysicalRequestGuard(limit=MAX_PHYSICAL_REQUESTS, transport=lambda *a, **k: "ok")
    with guard:
        report, failures = asyncio.run(
            _run_trial(
                provider_factory=lambda: ExhaustingProvider(),
                max_request_bytes=65536,
                factory_context={"case_id": None, "instances": []},
            )
        )
    assert guard.stopped_reason == "physical_request_cap"
    assert guard.summary()["physical_requests"] == MAX_PHYSICAL_REQUESTS
    assert report["cases"]["A_known_flat"]["outcome"] == "passed"
    assert report["cases"]["B_grouped_reordered"]["outcome"] == "blocked"
    assert report["cases"]["C_ambiguous_summary"]["outcome"] == "not_run"
    assert failures
    quality = _quality_section(report)
    assert quality["overall_status"] == "blocked"
    assert quality["B_proposal_matched_frozen_structure"] is None
    assert quality["C_proposal_safely_rejected"] is None
    assert quality["C_snapshot_activation_allowed"] is None


def test_quality_marks_partial_and_rejected_outcomes_distinctly():
    partial = _quality_section({
        "cases": {
            "A_known_flat": {"case_id": "A_known_flat", "outcome": "passed"},
            "B_grouped_reordered": {"case_id": "B_grouped_reordered", "outcome": "blocked",
                                     "error_kind": "transport_error"},
        },
    })
    assert partial["overall_status"] == "blocked"
    assert partial["B_deterministic_import_matched_frozen_events"] is None
    assert partial["C_proposal_safely_rejected"] is None

    failed = _quality_section({
        "cases": {
            "A_known_flat": {"case_id": "A_known_flat", "outcome": "passed"},
            "B_grouped_reordered": {"case_id": "B_grouped_reordered", "outcome": "failed",
                                     "error_kind": "proposal_mismatch", "proposal_matched": False},
            "C_ambiguous_summary": {"case_id": "C_ambiguous_summary", "outcome": "not_run"},
        },
    })
    assert failed["overall_status"] == "failed"
    assert failed["B_proposal_matched_frozen_structure"] is False
    assert failed["B_deterministic_import_matched_frozen_events"] is False
    assert failed["C_proposal_safely_rejected"] is None

from copy import deepcopy
import scripts.one_c_history_qwen_trial as trial_module


def _expected_snapshot(case_id):
    return sorted([
        {
            "item_code": event["item_code"], "item_name": event["item_name"],
            "source_row": event["source_row"], "quantity": event["quantity"],
            "reported_unit_price": event["reported_unit_price"],
            "amount": event["amount"], "currency_code": event["currency_code"],
        }
        for event in EXPECTED[case_id]["expected_events"]
    ], key=lambda entry: entry["source_row"])


def _base_actual(case_id):
    expected = EXPECTED[case_id]
    actual = {
        "case_id": case_id,
        "outcome": "pending",
        "error_kind": None,
        "preview": {
            "structure_plan_required": expected["structure_plan_required"],
            "mapping_required": expected["mapping_required"],
        },
        "analysis_status": None,
        "proposal_matched": None,
        "deterministic_matched": None,
        "confirmation_kind": None,
        "confirmed": None,
        "imported": None,
        "events": deepcopy(expected["expected_events"]),
        "ledger_roles": dict(expected["ledger_roles"]),
        "lookup": deepcopy(expected.get("lookup")),
        "snapshot_events": _expected_snapshot(case_id),
        "snapshot_unchanged": False,
    }
    if case_id == "A_known_flat":
        actual["imported"] = "succeeded"
    elif case_id == "B_grouped_reordered":
        actual.update({
            "analysis_status": "candidate_verified_for_human_confirmation",
            "proposal_matched": True,
            "deterministic_matched": True,
            "confirmation_kind": "automated_test",
            "confirmed": {"status": "structure_confirmed_for_import_review", "kind": "automated_test"},
            "imported": "succeeded",
        })
    else:
        actual.update({
            "analysis_status": "rejected",
            "snapshot_events": [],
            "snapshot_unchanged": True,
        })
    return actual


@pytest.mark.parametrize(
    "case_id,mutation",
    [
        ("A_known_flat", "events"),
        ("A_known_flat", "financial"),
        ("A_known_flat", "ledger"),
        ("A_known_flat", "lookup"),
        ("A_known_flat", "snapshot"),
        ("B_grouped_reordered", "import_failed"),
        ("B_grouped_reordered", "no_activation"),
        ("B_grouped_reordered", "events"),
        ("B_grouped_reordered", "ledger"),
        ("C_ambiguous_summary", "snapshot_changed"),
    ],
)
def test_pending_results_are_fully_evaluated_before_passed(case_id, mutation, monkeypatch):
    scenario = _base_actual(case_id)
    if mutation == "events":
        scenario["events"] = scenario["events"][:-1]
    elif mutation == "financial":
        scenario["events"][0]["reported_unit_price"] = "999"
    elif mutation == "ledger":
        scenario["ledger_roles"]["1"] = "event"
    elif mutation == "lookup":
        scenario["lookup"] = {"outcome": "NO_MATCH", "price": None}
    elif mutation == "snapshot":
        scenario["snapshot_events"] = []
    elif mutation == "import_failed":
        scenario["imported"] = "failed"
    elif mutation == "no_activation":
        scenario["snapshot_unchanged"] = True
    elif mutation == "snapshot_changed":
        scenario["snapshot_unchanged"] = False

    calls = {case: _base_actual(case) for case in ("A_known_flat", "B_grouped_reordered", "C_ambiguous_summary")}
    calls[case_id] = scenario

    async def fake_run_case(service, requested_case, factory_context=None):
        if factory_context is not None:
            factory_context["case_id"] = requested_case
        return deepcopy(calls[requested_case])

    monkeypatch.setattr(trial_module, "_run_case", fake_run_case)
    report, failures = asyncio.run(
        trial_module._run_trial(
            provider_factory=lambda: None,
            max_request_bytes=65536,
            factory_context={"case_id": None, "instances": []},
        )
    )

    assert report["cases"][case_id]["outcome"] == "failed"
    assert report["cases"][case_id]["failures"]
    assert failures
    quality = _quality_section(report)
    assert quality["overall_status"] == "failed"
    # The trial stops at the first failed document.
    later = [case for case in ("A_known_flat", "B_grouped_reordered", "C_ambiguous_summary")]
    index = later.index(case_id)
    for case in later[index + 1:]:
        assert report["cases"][case]["outcome"] == "not_run"


def test_global_failures_override_a_green_quality_report():
    report = {
        "cases": {case: _base_actual(case) for case in ("A_known_flat", "B_grouped_reordered", "C_ambiguous_summary")},
        "global_failures": ["privacy: provider request leaks a document hash"],
    }
    for case in report["cases"].values():
        case["outcome"] = "passed"
    quality = _quality_section(report)
    assert quality["overall_status"] == "failed"


def test_model_response_unusable_is_not_proof_of_safe_understanding():
    scenario = _base_actual("C_ambiguous_summary")
    scenario["analysis_status"] = "rejected"
    scenario["rejection_kind"] = "model_response_unusable"
    scenario["outcome"] = "blocked"
    quality = _quality_section({"cases": {"C_ambiguous_summary": scenario}})
    assert quality["C_proposal_safely_rejected"] is not True
    assert quality["C_snapshot_activation_allowed"] is None
    assert quality["overall_status"] == "blocked"


def test_marker_and_lock_are_held_for_the_whole_live_attempt(tmp_path, monkeypatch):
    for name, value in _env().items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AVERON_QWEN_TRIAL_REPEAT_CONFIRM", raising=False)
    state_dir = tmp_path / "state"
    observed = {}

    async def fake_run_trial(**kwargs):
        observed["marker_during_run"] = (state_dir / "completed.json").exists()
        observed["lock_during_run"] = (state_dir / "live.lock").exists()
        return {"cases": {}, "failures": []}, []

    monkeypatch.setattr(trial_module, "_run_trial", fake_run_trial)
    first = run_live(out_dir=tmp_path / "out-a", allow_real_provider=True, state_dir=state_dir)
    assert first.failures == []
    assert observed == {"marker_during_run": True, "lock_during_run": True}
    assert not (state_dir / "live.lock").exists()
    assert (state_dir / "completed.json").exists()

    second = run_live(out_dir=tmp_path / "out-b", allow_real_provider=True, state_dir=state_dir)
    assert second.report["blocked"] is True
    assert second.failures == ["previous_paid_trial_requires_repeat_confirmation"]
    assert not (state_dir / "live.lock").exists()


@pytest.mark.parametrize("value", ["1e1000", "-1e1000", "1e400", "1e999999999999999999"])
def test_preflight_rejects_absurd_decimal_money_without_raising(value):
    preflight = build_preflight(
        environ=_env(AVERON_QWEN_TRIAL_KEY_LIMIT_RUB=value), allow_real_provider=True,
    )
    assert preflight["ok"] is False
    assert preflight["blockers"]
    assert preflight["remaining_rub"] is None or math.isfinite(preflight["remaining_rub"])

def test_c_broken_model_answer_is_blocked_not_treated_as_understanding(tmp_path):
    class BrokenProvider:
        configured = True
        key = "fake-yandex"
        model = "fake-qwen-structural"

        def complete(self, messages, **kwargs):
            return "{broken json"

    service = _service(tmp_path)
    service.structure_ai_provider_factory = lambda: BrokenProvider()
    actual = asyncio.run(_run_case(service, "C_ambiguous_summary"))
    assert actual["analysis_status"] == "rejected"
    assert actual["rejection_kind"] == "model_response_unusable"
    assert actual["outcome"] == "blocked"
    assert actual["confirmed"] is None and actual["imported"] is None
    assert service.repository.active_metadata() is None

def test_dry_run_privacy_failure_is_a_global_report_failure(tmp_path, monkeypatch):
    from scripts.one_c_history_qwen_trial import run_dry_run

    monkeypatch.setattr(trial_module, "_privacy_failures", lambda provider: ["leaked sentinel"])
    run = run_dry_run(out_dir=tmp_path)
    assert "leaked sentinel" in run.failures
    assert run.report["global_failures"] == ["leaked sentinel"]
    assert run.report["quality"]["overall_status"] == "failed"


def test_explicit_repeat_confirmation_allows_a_second_paid_attempt(tmp_path, monkeypatch):
    for name, value in _env().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AVERON_QWEN_TRIAL_REPEAT_CONFIRM", "I_ACCEPT_REPEAT_REAL_CHARGES")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "completed.json").write_text('{"status": "completed"}', encoding="utf-8")
    calls = {"n": 0}

    async def fake_run_trial(**kwargs):
        calls["n"] += 1
        return {"cases": {}, "failures": [], "global_failures": []}, []

    monkeypatch.setattr(trial_module, "_run_trial", fake_run_trial)
    run = run_live(out_dir=tmp_path / "out", allow_real_provider=True, state_dir=state_dir)
    assert calls["n"] == 1
    assert not run.report.get("blocked")
    assert not (state_dir / "live.lock").exists()
    assert (state_dir / "completed.json").exists()

def test_correct_plan_with_other_region_ids_passes():
    response = _fake_response("B_grouped_reordered", "")
    response["regions"][0]["region_id"] = "section-1"
    response["regions"][1]["region_id"] = "section-2"
    provider = FakeTrialProvider(
        {
            "B_grouped_reordered": response,
            "C_ambiguous_summary": _fake_response("C_ambiguous_summary", ""),
        },
        case_ids=["B_grouped_reordered", "C_ambiguous_summary"],
    )
    report, failures = asyncio.run(
        trial_module._run_trial(
            provider_factory=lambda: provider,
            max_request_bytes=65536,
            factory_context={"case_id": None, "instances": []},
        )
    )
    assert failures == []
    assert {case["outcome"] for case in report["cases"].values()} == {"passed"}
    assert report["cases"]["B_grouped_reordered"]["proposal_matched"] is True
    assert report["cases"]["B_grouped_reordered"]["deterministic_matched"] is True
    assert _quality_section(report)["overall_status"] == "passed"

def _owner_budget_env(**updates):
    env = {
        "AVERON_QWEN_TRIAL_CONFIRM": CONFIRMATION_TOKEN,
        "AVERON_QWEN_TRIAL_API_KEY": "fake-trial-key",
        "AVERON_QWEN_TRIAL_MODEL": "gpt://folder/qwen/test",
        "AVERON_QWEN_TRIAL_BASE_URL": "https://ai.example/v1",
        "AVERON_QWEN_TRIAL_SECONDS": "600",
        "AVERON_QWEN_TRIAL_PRICE_IN_RUB_PER_1K": "0.20",
        "AVERON_QWEN_TRIAL_PRICE_OUT_RUB_PER_1K": "0.30",
        "AVERON_QWEN_TRIAL_OWNER_BUDGET_RUB": "50",
        "AVERON_QWEN_TRIAL_OWNER_BUDGET_CONFIRM": "I_ACCEPT_OWNER_AUTHORIZED_BUDGET",
    }
    env.update(updates)
    return env


def test_owner_authorized_budget_mode_is_not_a_provider_cap():
    preflight = build_preflight(environ=_owner_budget_env(), allow_real_provider=True)
    assert preflight["ok"] is True
    assert preflight["owner_authorized_budget"] is True
    assert preflight["external_limit_role"] == "owner_authorized_budget_without_provider_cap"
    assert preflight["external_limit_rub"] is None
    assert preflight["external_spent_rub"] is None
    assert preflight["remaining_rub"] == 50.0
    assert preflight["worst_case_cost_rub"] == 31.1296
    assert preflight["app_enforces_money_limit"] is False


@pytest.mark.parametrize(
    "updates",
    [
        {"AVERON_QWEN_TRIAL_OWNER_BUDGET_CONFIRM": ""},
        {"AVERON_QWEN_TRIAL_OWNER_BUDGET_CONFIRM": "wrong"},
        {"AVERON_QWEN_TRIAL_OWNER_BUDGET_RUB": "NaN"},
        {"AVERON_QWEN_TRIAL_OWNER_BUDGET_RUB": "Infinity"},
        {"AVERON_QWEN_TRIAL_OWNER_BUDGET_RUB": "0"},
        {"AVERON_QWEN_TRIAL_OWNER_BUDGET_RUB": "30"},
        {"AVERON_QWEN_TRIAL_OWNER_BUDGET_RUB": "1e1000"},
        {"AVERON_QWEN_TRIAL_PRICE_OUT_RUB_PER_1K": "0"},
    ],
)
def test_owner_authorized_budget_mode_keeps_strict_checks(updates):
    preflight = build_preflight(environ=_owner_budget_env(**updates), allow_real_provider=True)
    assert preflight["ok"] is False
    assert preflight["blockers"]
