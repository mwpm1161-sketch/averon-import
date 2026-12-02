"""Addressed B3.4a GPT-6 closure findings; offline fixtures only."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
import sqlite3

import pytest

from averon_import.services.ai_first import dispatch_policy
from averon_import.services.ai_first.coordination_contracts import (
    Outcome, canonical, fingerprint,
)
from averon_import.services.ai_first.durable_job_contracts import PageOutcomeProjection
from averon_import.services.ai_first.durable_job_store import DurableJobStore
from test_ai_first_b34a_review_fixes import (
    _attempt, _intent, _job, _page, _recover, _rewrite_receipt,
    _runtime, _submit, case, uuid5_hex,
)
from test_ai_first_durable_dispatch import image, open_runtime
from test_ai_first_qwen_vision_adapter import FakeTransport
from averon_import.services.ai_first.orchestration import PageExtractionRequest
from averon_import.services.ocr.qwen_vision_client import _HttpsTransport


@pytest.fixture(autouse=True)
def closure_offline_mode(monkeypatch):
    monkeypatch.setenv("AVERON_AI_DURABLE_DISPATCH", "1")
    monkeypatch.setattr(dispatch_policy, "_required", False)

    def denied(*_args, **_kwargs):
        raise AssertionError("real provider/network forbidden")

    monkeypatch.setattr(_HttpsTransport, "post", denied)
    for method in ("connect", "connect_ex"):
        original = getattr(socket.socket, method)

        def local_only(sock, address, _original=original):
            if isinstance(address, tuple) and not ipaddress.ip_address(address[0]).is_loopback:
                raise AssertionError("real provider/network forbidden")
            return _original(sock, address)

        monkeypatch.setattr(socket.socket, method, local_only)
    yield


def _publish_b34a_unknown_receipt(case, receipt, runtime, attempt_id, *, rewind=True):
    ledger, owner = runtime.dispatcher.ledger, runtime.dispatcher._owner
    with sqlite3.connect(case.ledger.path) as connection:
        connection.execute(
            "UPDATE durable_job_pages SET attempt_id=?,state='send_committed',revision=revision+1"
            " WHERE job_id=? AND page_number=1",
            (attempt_id, receipt.job_id))
    claim = ledger.claim_for_attempt(owner, attempt_id)
    attempt = _attempt(case.ledger.path, attempt_id)
    digest = fingerprint(["valid B3.4 unknown", attempt_id])
    outcome = Outcome(uuid5_hex(attempt_id), attempt_id, attempt["request_digest"],
                      digest, "unknown", None)
    page = PageOutcomeProjection("unknown_outcome", "dispatch_unknown", 0, digest)
    ledger.record_job_outcome(owner, outcome, job_claim=claim, page=page,
                              generation=case.financial.run.generation)
    if not rewind:
        return
    with sqlite3.connect(case.ledger.path) as connection:
        trigger = connection.execute(
            "SELECT sql FROM sqlite_schema WHERE name='durable_page_identity'").fetchone()[0]
        connection.execute("DROP TRIGGER durable_page_identity")
        connection.execute(
            "UPDATE durable_job_pages SET attempt_id=NULL,state='claimed',safe_code=NULL,"
            "result_bytes=0,evidence_digest=NULL,revision=revision+1"
            " WHERE job_id=? AND page_number=1", (receipt.job_id,))
        connection.execute(trigger)


@pytest.mark.parametrize("field", ["job_id", "generation", "claim_cancel_revision", "page_projection"])
def test_r30_rejects_mismatched_b34a_unknown_receipt_without_attachment(case, field):
    receipt, runtime, attempt_id = _intent(case, legacy=True)
    _publish_b34a_unknown_receipt(case, receipt, runtime, attempt_id)
    operation_id = uuid5_hex(attempt_id)

    def damage(row):
        request = json.loads(row["request_json"])
        if field == "job_id":
            request["job_id"] = "f" * 32
        elif field == "generation":
            request["generation"] += 1
        elif field == "claim_cancel_revision":
            request["claim_cancel_revision"] += 1
        else:
            request["page_projection"]["safe_code"] = "unsupported_projection"
        row["request_json"] = canonical(request)
        row["request_digest"] = fingerprint(request)

    _rewrite_receipt(case, operation_id, damage)
    before_attempt = _attempt(case.ledger.path, attempt_id)
    with sqlite3.connect(case.ledger.path) as connection:
        before_operations = connection.execute(
            "SELECT * FROM operations ORDER BY operation_id").fetchall()
        before_scopes = (
            connection.execute("SELECT blocked FROM billing_scopes WHERE scope_id='billing'").fetchone()[0],
            connection.execute("SELECT blocked FROM quota_scopes WHERE scope_id='quota'").fetchone()[0],
        )

    report = _recover(case, runtime)

    assert not report.clean
    assert _attempt(case.ledger.path, attempt_id) == before_attempt
    page = _page(case.ledger.path, receipt.job_id, 1)
    assert page["state"] == "blocked" and page["attempt_id"] is None
    assert _job(case.ledger.path, receipt.job_id)["state"] == "blocked"
    with sqlite3.connect(case.ledger.path) as connection:
        assert connection.execute("SELECT * FROM operations ORDER BY operation_id").fetchall() == before_operations
        after_scopes = (
            connection.execute("SELECT blocked FROM billing_scopes WHERE scope_id='billing'").fetchone()[0],
            connection.execute("SELECT blocked FROM quota_scopes WHERE scope_id='quota'").fetchone()[0],
        )
    assert after_scopes == before_scopes == (1, 1)

    blocked_page_before = _page(case.ledger.path, receipt.job_id, 1)
    blocked_job_before = _job(case.ledger.path, receipt.job_id)
    repeated = _recover(case, runtime)
    assert not repeated.clean
    assert _page(case.ledger.path, receipt.job_id, 1) == blocked_page_before
    assert _job(case.ledger.path, receipt.job_id) == blocked_job_before
    assert _attempt(case.ledger.path, attempt_id) == before_attempt
    with sqlite3.connect(case.ledger.path) as connection:
        assert connection.execute("SELECT * FROM operations ORDER BY operation_id").fetchall() == before_operations


def test_r30_exact_b34a_receipt_cannot_prove_claimed_projection_causality(case):
    receipt, runtime, attempt_id = _intent(case, legacy=True)
    _publish_b34a_unknown_receipt(case, receipt, runtime, attempt_id)
    before_attempt = _attempt(case.ledger.path, attempt_id)
    with sqlite3.connect(case.ledger.path) as connection:
        before_operations = connection.execute(
            "SELECT * FROM operations ORDER BY operation_id").fetchall()

    report = _recover(case, runtime)

    assert not report.clean and not report.repaired
    assert _attempt(case.ledger.path, attempt_id) == before_attempt
    page = _page(case.ledger.path, receipt.job_id, 1)
    assert page["state"] == "blocked" and page["attempt_id"] is None
    assert _job(case.ledger.path, receipt.job_id)["state"] == "blocked"
    with sqlite3.connect(case.ledger.path) as connection:
        assert connection.execute("SELECT * FROM operations ORDER BY operation_id").fetchall() == before_operations
        assert connection.execute("SELECT blocked FROM billing_scopes WHERE scope_id='billing'").fetchone()[0] == 1
        assert connection.execute("SELECT blocked FROM quota_scopes WHERE scope_id='quota'").fetchone()[0] == 1
    before_projection = page, _job(case.ledger.path, receipt.job_id)
    assert not _recover(case, runtime).clean
    assert before_projection == (_page(case.ledger.path, receipt.job_id, 1),
                                 _job(case.ledger.path, receipt.job_id))


@pytest.mark.parametrize("field", ["job_id", "generation", "claim_cancel_revision", "page_projection"])
def test_stable_b34a_unknown_receipt_still_requires_full_exact_payload(case, field):
    receipt, runtime, attempt_id = _intent(case)
    _publish_b34a_unknown_receipt(case, receipt, runtime, attempt_id, rewind=False)

    def damage(row):
        request = json.loads(row["request_json"])
        if field == "job_id":
            request[field] = "f" * 32
        elif field == "page_projection":
            request[field]["safe_code"] = "unsupported_projection"
        else:
            request[field] += 1
        row["request_json"], row["request_digest"] = canonical(request), fingerprint(request)

    _rewrite_receipt(case, uuid5_hex(attempt_id), damage)
    before = (_page(case.ledger.path, receipt.job_id, 1), _job(case.ledger.path, receipt.job_id),
              _attempt(case.ledger.path, attempt_id))
    with sqlite3.connect(case.ledger.path) as connection:
        operations = connection.execute("SELECT * FROM operations ORDER BY operation_id").fetchall()
    assert not _recover(case, runtime).clean
    assert before == (_page(case.ledger.path, receipt.job_id, 1), _job(case.ledger.path, receipt.job_id),
                      _attempt(case.ledger.path, attempt_id))
    with sqlite3.connect(case.ledger.path) as connection:
        assert connection.execute("SELECT * FROM operations ORDER BY operation_id").fetchall() == operations


@pytest.mark.parametrize("corrupt_identity", [False, True])
def test_startup_handles_historical_b2_v1_pending_in_shared_evidence_root(case, corrupt_identity):
    # The original B2 dispatcher and the B3.4 job-managed dispatcher receive
    # the same evidence path, matching the supported caller-supplied composition.
    b2_payload = {**case.runtime.payload, "schema_version": 2,
                  "maintenance_root": str(case.control)}
    b2 = open_runtime(b2_payload, FakeTransport())
    attempt_id = b2.dispatcher.attempt_id(b2.run.run_id, 1)
    request = PageExtractionRequest(
        "pdf-sha256:" + b2.run.source_digest, 1, image(1), b2.run.run_id)
    asyncio.run(b2.adapter.extract(request))
    payload = b2.dispatcher.evidence.read(attempt_id)
    assert payload["version"] == 1
    attempt_before = _attempt(case.ledger.path, attempt_id)
    if corrupt_identity:
        payload["attempt"]["run_id"] = "f" * 32
        b2.dispatcher.evidence.path(attempt_id).write_bytes(
            b2.dispatcher.evidence._payload_bytes(payload))
        payload = b2.dispatcher.evidence.read(attempt_id)
    b2.dispatcher.close()

    final = case.runtime.payload["evidence"]
    from pathlib import Path
    final = Path(final) / f"{attempt_id}.json"
    pending = final.with_suffix(".pending")
    final.replace(pending)

    job_runtime = _runtime(case)
    try:
        startup = job_runtime.dispatcher.startup
        if corrupt_identity:
            assert startup["published"] == ()
            assert startup["publication_conflicts"]
            assert not startup["admission_open"]
            assert pending.is_file() and not final.exists()
        else:
            assert startup["published"] == (attempt_id,), startup
            assert startup["publication_conflicts"] == ()
            assert startup["admission_open"]
            assert final.is_file() and not pending.exists()
            assert job_runtime.dispatcher.evidence.read(attempt_id)["version"] == 1
        assert _attempt(case.ledger.path, attempt_id) == attempt_before
    finally:
        job_runtime.dispatcher.close()
