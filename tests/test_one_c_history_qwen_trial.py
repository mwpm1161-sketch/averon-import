from __future__ import annotations

import io
import json
import time
import urllib.error
import urllib.request

import pytest

from averon_import.ai.config import ProviderSettings
from averon_import.ai.provider import OpenAICompatibleProvider
from scripts.one_c_history_qwen_trial import (
    CASE_IDS,
    CONFIRMATION_TOKEN,
    MAX_PHYSICAL_REQUESTS,
    PhysicalRequestGuard,
    TrialStop,
    build_preflight,
    document_bytes,
    run_dry_run,
    run_live,
)


class FakeHTTPResponse:
    status = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self, payload: dict):
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit: int = -1) -> bytes:
        return self.payload if limit < 0 else self.payload[:limit]

    def getcode(self) -> int:
        return self.status


def _provider_response() -> dict:
    return {"choices": [{"message": {"content": "{}"}}]}


def test_dry_run_matches_frozen_expectations_with_two_fake_calls(tmp_path):
    run = run_dry_run(out_dir=tmp_path)

    assert run.failures == []
    assert run.report["cases"][CASE_IDS[0]]["preview"]["structure_plan_required"] is False
    assert run.report["cases"][CASE_IDS[1]]["analysis_status"] == "candidate_verified_for_human_confirmation"
    assert run.report["cases"][CASE_IDS[2]]["analysis_status"] == "rejected"
    # Exactly one fake call for the interpretable document and one for the
    # ambiguous document; the known format never reaches AI.
    assert run.provider_calls == 2
    assert [message["role"] for message in run.serialized_requests[0]] == ["system", "user"]
    assert run.guard["physical_requests"] == 0
    assert run.report["privacy_failures"] == []

    files = sorted(path.name for path in tmp_path.iterdir())
    assert files == [
        "A_known_flat.xlsx",
        "B_grouped_reordered.xlsx",
        "C_ambiguous_summary.xlsx",
        "expectations.json",
        "fake_provider_requests.json",
        "report.json",
    ]
    saved = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert saved["failures"] == []


def test_fake_provider_requests_contain_no_gold_maps_or_source_values(tmp_path):
    run = run_dry_run(out_dir=tmp_path)
    banned = (
        "ART-1", "WASH-1", "Клапан серия А", "Шайба усиленная", "TDSheet",
        "grouped-a", "grouped-b", "KNOWN-1", "Клапан М-500",
    )
    for messages in run.serialized_requests:
        serialized = json.dumps(messages, ensure_ascii=False)
        assert "sheet_1" in serialized
        assert "response_shape" in serialized
        for token in banned:
            assert token not in serialized
        for case_id in CASE_IDS:
            assert __import__("hashlib").sha256(document_bytes(case_id)).hexdigest() not in serialized
        assert len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= 64 * 1024


def test_physical_guard_counts_auth_retries_and_stops_at_two():
    calls = []

    def transport(request, timeout):
        calls.append(timeout)
        if len(calls) == 1:
            raise urllib.error.HTTPError(request.full_url, 401, "denied", {}, io.BytesIO(b"x"))
        return FakeHTTPResponse(_provider_response())

    settings = ProviderSettings(
        key="yandex", label="trial", base_url="https://ai.example/v1",
        model="gpt://folder/qwen/test", api_key="fake-trial-key",
        auth_schemes=("Bearer", "Api-Key"),
    )
    provider = OpenAICompatibleProvider(settings, timeout_seconds=5, temperature=0, max_tokens=64)
    guard = PhysicalRequestGuard(limit=MAX_PHYSICAL_REQUESTS, transport=transport)
    original = urllib.request.urlopen
    with guard:
        assert provider.complete([{"role": "user", "content": "ping"}]) == "{}"
        # Two physical attempts: the 401 retry and the successful second scheme.
        assert len(guard.records) == 2
        assert [record.outcome for record in guard.records] == ["error", "ok"]
        assert all(record.model == "gpt://folder/qwen/test" for record in guard.records)
        with pytest.raises(TrialStop):
            urllib.request.urlopen(
                urllib.request.Request("https://ai.example/v1/chat/completions", data=b"{}")
            )
    assert guard.stopped_reason == "physical_request_cap"
    assert urllib.request.urlopen is original
    assert len(calls) == 2


def test_physical_guard_enforces_deadline_request_size_and_stop_file(tmp_path):
    def transport(request, timeout):
        raise AssertionError("must not reach the transport")

    guard = PhysicalRequestGuard(transport=transport)
    guard.deadline = time.monotonic() - 1
    with guard, pytest.raises(TrialStop):
        urllib.request.urlopen(urllib.request.Request("https://ai.example/v1", data=b"{}"))
    assert guard.stopped_reason == "trial_deadline"

    small = PhysicalRequestGuard(max_request_bytes=4, transport=transport)
    with small, pytest.raises(TrialStop):
        urllib.request.urlopen(urllib.request.Request("https://ai.example/v1", data=b"12345"))
    assert small.stopped_reason == "request_bytes_exceeded"

    stop_file = tmp_path / "STOP"
    stop_file.write_text("stop", encoding="utf-8")
    stopped = PhysicalRequestGuard(transport=transport, stop_file=stop_file)
    with stopped, pytest.raises(TrialStop):
        urllib.request.urlopen(urllib.request.Request("https://ai.example/v1", data=b"{}"))
    assert stopped.stopped_reason == "stop_file_present"


def _complete_env(**updates: str) -> dict[str, str]:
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


def test_preflight_requires_explicit_opt_in_and_verifiable_money_limit():
    blocked = build_preflight(environ={}, allow_real_provider=False)
    assert blocked["ok"] is False
    assert "explicit_allow_real_provider_flag_missing" in blocked["blockers"]
    assert "owner_confirmation_token_missing" in blocked["blockers"]
    assert "separate_trial_api_key_missing" in blocked["blockers"]

    ok = build_preflight(environ=_complete_env(), allow_real_provider=True)
    assert ok["ok"] is True
    assert ok["blockers"] == []
    assert ok["remaining_rub"] == 1000.0
    assert ok["worst_case_cost_rub"] <= ok["remaining_rub"]
    assert ok["max_physical_requests"] == 2
    assert ok["api_key_present"] is True
    assert "fake-trial-key" not in json.dumps(ok)

    too_small = build_preflight(
        environ=_complete_env(AVERON_QWEN_TRIAL_KEY_LIMIT_RUB="0.001"),
        allow_real_provider=True,
    )
    assert too_small["ok"] is False
    assert "worst_case_cost_exceeds_external_remaining_limit" in too_small["blockers"]

    assert build_preflight(
        environ=_complete_env(AVERON_QWEN_TRIAL_SECONDS="3600"),
        allow_real_provider=True,
    )["ok"] is False


def test_live_mode_never_touches_network_without_envelope(tmp_path, monkeypatch):
    monkeypatch.delenv("AVERON_QWEN_TRIAL_API_KEY", raising=False)
    original = urllib.request.urlopen
    run = run_live(out_dir=tmp_path, allow_real_provider=False, state_dir=tmp_path / "state")
    assert run.report["blocked"] is True
    assert urllib.request.urlopen is original
    assert run.guard == {}
    assert run.failures
    assert "explicit_allow_real_provider_flag_missing" in run.failures
    saved = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert saved["blocked"] is True


def test_live_mode_refuses_a_second_concurrent_process(tmp_path, monkeypatch):
    for name, value in _complete_env().items():
        monkeypatch.setenv(name, value)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    lock = state_dir / "live.lock"
    lock.write_text("other-pid", encoding="utf-8")
    original = urllib.request.urlopen
    run = run_live(out_dir=tmp_path / "out", allow_real_provider=True, state_dir=state_dir)
    assert run.report["blocked"] is True
    assert run.failures == ["another_live_trial_is_running"]
    assert urllib.request.urlopen is original
    assert lock.exists()
