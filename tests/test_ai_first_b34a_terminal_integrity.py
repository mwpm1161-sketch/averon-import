"""R-09/R-10 terminal integrity regression, promoted from the four-case probe."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import sqlite3
from uuid import uuid4

import pytest

from averon_import.services.ai_first.coordination_contracts import CoordinationError, canonical, fingerprint
from averon_import.services.ai_first.durable_job_store import DurableJobStore
from averon_import.services.ai_first.orchestration import PageExtractionRequest
from b32_test_support import close_case, make_case, new_generation
from test_ai_first_b34a_final_closure import closure_offline_mode
from test_ai_first_b34a_review_fixes import (
    _attempt, _job, _page, _reseal, _rewrite_receipt, _runtime, _submit, uuid5_hex,
)
from test_ai_first_durable_dispatch import image

pytestmark = pytest.mark.usefixtures("closure_offline_mode")


@pytest.fixture(params=[1, 2], ids=["one_page", "two_pages"])
def terminal_case(tmp_path, request):
    value = make_case(tmp_path / "terminal", pages=request.param)
    try:
        yield value
    finally:
        if getattr(value, "active_runtime", None) is not None:
            value.active_runtime.dispatcher.close()
        close_case(value)


def _complete_job(case):
    receipt = _submit(case)
    runtime = _runtime(case)
    backend = DurableJobStore(runtime.dispatcher.ledger, case.execution_store)
    for number in range(1, case.actor.page_count + 1):
        claim = backend._claim_page_for_dispatch(case.actor, runtime.dispatcher._owner,
                                                 receipt.job_id, number)
        request = PageExtractionRequest("pdf-sha256:" + runtime.run.source_digest,
            number, image(number), runtime.run.run_id, job_claim=claim)
        asyncio.run(runtime.adapter.extract(request))
    assert _job(case.ledger.path, receipt.job_id)["state"] == "completed"
    return receipt, runtime


def _business_rows(case, *, financial_only=False):
    # Owner lease/high-water bookkeeping is excluded; every business table is
    # compared byte-for-byte, including B1 history, receipts and scope blocks.
    excluded = {"meta"}
    if financial_only:
        excluded |= {"durable_jobs", "durable_job_pages"}
    with sqlite3.connect(case.ledger.path) as connection:
        tables = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {name: connection.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall()
                for name in tables if name not in excluded}


def _repeat_read_only(case, runtime):
    before = _business_rows(case)
    calls = len(runtime.transport.calls)
    runtime.dispatcher.startup_recovery()
    assert _business_rows(case) == before
    assert len(runtime.transport.calls) == calls == 0


def _corrupt_page(case, job_id, **fields):
    with sqlite3.connect(case.ledger.path) as connection:
        assignments = ",".join(name + "=?" for name in fields)
        connection.execute("UPDATE durable_job_pages SET " + assignments +
            ",revision=revision+1 WHERE job_id=? AND page_number=1", (*fields.values(), job_id))


def test_r10_successful_job_downgrades_rollup_when_terminal_evidence_is_missing(terminal_case):
    case = terminal_case
    receipt, runtime = _complete_job(case)
    job_before = _job(case.ledger.path, receipt.job_id)
    financial_before = _business_rows(case, financial_only=True)
    attempt_id = _page(case.ledger.path, receipt.job_id, 1)["attempt_id"]
    runtime.dispatcher.evidence.path(attempt_id).unlink()
    runtime.dispatcher.close()

    recovered = _runtime(case)

    page, job = _page(case.ledger.path, receipt.job_id, 1), _job(case.ledger.path, receipt.job_id)
    assert (page["state"], page["safe_code"], page["result_bytes"]) == ("failed", "evidence_missing", 0)
    assert job["state"] == ("failed" if case.actor.page_count == 1 else "completed_with_errors")
    assert job["finished_at"] == job_before["finished_at"]
    assert job["revision"] == job_before["revision"] + 1
    assert job["updated_at"] != job_before["updated_at"]
    assert _business_rows(case, financial_only=True) == financial_before
    assert recovered.transport.calls == []
    _repeat_read_only(case, recovered)
    with pytest.raises(CoordinationError, match="durable_job_not_dispatchable"):
        DurableJobStore(recovered.dispatcher.ledger, case.execution_store)._claim_page_for_dispatch(
            case.actor, recovered.dispatcher._owner, receipt.job_id, 1)


def test_r09_valid_evidence_repairs_a_divergent_terminal_page_projection(terminal_case):
    case = terminal_case
    receipt, runtime = _complete_job(case)
    original = _page(case.ledger.path, receipt.job_id, 1)
    job_before = _job(case.ledger.path, receipt.job_id)
    financial_before = _business_rows(case, financial_only=True)
    _corrupt_page(case, receipt.job_id, safe_code="incorrect_projection")
    runtime.dispatcher.close()

    recovered = _runtime(case)

    page = _page(case.ledger.path, receipt.job_id, 1)
    assert {key: value for key, value in page.items() if key != "revision"} == {
        key: value for key, value in original.items() if key != "revision"}
    assert page["revision"] == original["revision"] + 2  # corruption, then one repair
    assert _job(case.ledger.path, receipt.job_id) == job_before
    assert _business_rows(case, financial_only=True) == financial_before
    _repeat_read_only(case, recovered)


def test_r09_repairs_all_projection_fields_without_reopening_terminal_job(terminal_case):
    case = terminal_case
    receipt, runtime = _complete_job(case)
    original = _page(case.ledger.path, receipt.job_id, 1)
    job_before = _job(case.ledger.path, receipt.job_id)
    _corrupt_page(case, receipt.job_id, state="incomplete", safe_code="incorrect_projection",
                  result_bytes=1, evidence_digest="0" * 64)
    runtime.dispatcher.close()
    recovered = _runtime(case)
    page = _page(case.ledger.path, receipt.job_id, 1)
    assert (page["state"], page["safe_code"], page["result_bytes"], page["evidence_digest"]) == (
        original["state"], original["safe_code"], original["result_bytes"], original["evidence_digest"])
    assert _job(case.ledger.path, receipt.job_id) == job_before
    _repeat_read_only(case, recovered)


def test_r10_invalid_final_preserves_b1_terminal_and_original_finished_at(terminal_case):
    case = terminal_case
    receipt, runtime = _complete_job(case)
    job_before = _job(case.ledger.path, receipt.job_id)
    financial_before = _business_rows(case, financial_only=True)
    attempt_id = _page(case.ledger.path, receipt.job_id, 1)["attempt_id"]
    runtime.dispatcher.evidence.path(attempt_id).write_bytes(b"invalid final evidence")
    runtime.dispatcher.close()
    recovered = _runtime(case)
    assert _page(case.ledger.path, receipt.job_id, 1)["safe_code"] == "evidence_missing"
    assert _job(case.ledger.path, receipt.job_id)["state"] != "completed"
    assert _job(case.ledger.path, receipt.job_id)["finished_at"] == job_before["finished_at"]
    assert _business_rows(case, financial_only=True) == financial_before
    _repeat_read_only(case, recovered)


@pytest.mark.parametrize("damage", ["receipt_projection", "evidence_identity"])
def test_r09_contradictory_terminal_proofs_fail_closed_without_financial_writes(terminal_case, damage):
    case = terminal_case
    receipt, runtime = _complete_job(case)
    finished = _job(case.ledger.path, receipt.job_id)["finished_at"]
    attempt_id = _page(case.ledger.path, receipt.job_id, 1)["attempt_id"]
    if damage == "receipt_projection":
        def corrupt(row):
            import json
            request = json.loads(row["request_json"])
            request["page_projection"]["state"] = "incomplete"
            row["request_json"], row["request_digest"] = canonical(request), fingerprint(request)
        _rewrite_receipt(case, uuid5_hex(attempt_id), corrupt)
    else:
        _reseal(runtime.dispatcher.evidence, attempt_id,
                lambda payload: payload.update(owner_epoch=payload["owner_epoch"] + 1))
    financial_before = _business_rows(case, financial_only=True)
    runtime.dispatcher.close()
    recovered = _runtime(case)
    assert not recovered.dispatcher.startup["recovery"].clean
    assert _page(case.ledger.path, receipt.job_id, 1)["state"] == "failed"
    assert _job(case.ledger.path, receipt.job_id)["state"] in ("failed", "completed_with_errors")
    assert _job(case.ledger.path, receipt.job_id)["finished_at"] == finished
    assert _business_rows(case, financial_only=True) == financial_before
    _repeat_read_only(case, recovered)


def test_integrity_downgrade_preserves_original_finished_at_across_multiple_losses(terminal_case):
    case = terminal_case
    receipt, runtime = _complete_job(case)
    finished = _job(case.ledger.path, receipt.job_id)["finished_at"]
    runtime.dispatcher.close()
    for number in range(1, case.actor.page_count + 1):
        attempt_id = _page(case.ledger.path, receipt.job_id, number)["attempt_id"]
        runtime.dispatcher.evidence.path(attempt_id).unlink()
        with case.ledger.dispatcher_for_jobs() as owner:
            assert case.ledger.recover_unsettled(owner, evidence=runtime.dispatcher.evidence).clean
        assert _job(case.ledger.path, receipt.job_id)["finished_at"] == finished
    assert _job(case.ledger.path, receipt.job_id)["state"] == "failed"


@pytest.mark.parametrize("damage", ["missing", "projection"])
def test_historical_terminal_recovery_leaves_active_new_generation_job_unchanged(terminal_case, damage):
    case = terminal_case
    receipt, runtime = _complete_job(case)
    finished = _job(case.ledger.path, receipt.job_id)["finished_at"]
    attempt_id = _page(case.ledger.path, receipt.job_id, 1)["attempt_id"]
    if damage == "missing":
        runtime.dispatcher.evidence.path(attempt_id).unlink()
    else:
        _corrupt_page(case, receipt.job_id, safe_code="incorrect_projection")
    runtime.dispatcher.close()
    actor, _run = new_generation(case, document_id=case.actor.document_id)
    active = case.backend.submit(actor, replace(case.request, operation_id=uuid4().hex),
        financial=case.current_financial, execution_profile=case.profile)
    with case.ledger.dispatcher_for_jobs() as owner:
        case.backend._claim_page_for_dispatch(actor, owner, active.job_id, 1)
        active_before = (_job(case.ledger.path, active.job_id),
            [_page(case.ledger.path, active.job_id, n) for n in range(1, actor.page_count + 1)])
        assert active_before[0]["state"] == "running"
        financial_before = _business_rows(case, financial_only=True)
        report = case.ledger.recover_unsettled(owner, evidence=runtime.dispatcher.evidence)
        assert report.clean
        after_first = _business_rows(case)
        assert case.ledger.recover_unsettled(owner, evidence=runtime.dispatcher.evidence).clean
        assert _business_rows(case) == after_first
    assert active_before == (_job(case.ledger.path, active.job_id),
        [_page(case.ledger.path, active.job_id, n) for n in range(1, actor.page_count + 1)])
    assert _job(case.ledger.path, receipt.job_id)["finished_at"] == finished
    assert _business_rows(case, financial_only=True) == financial_before
