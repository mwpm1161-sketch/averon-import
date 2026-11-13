"""F1-F10 regression cases. Receipts originate in the real B1/B3.4 writers."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import asdict, replace
import json
import sqlite3
from uuid import uuid4

import pytest

from averon_import.services.ai_first.coordination_contracts import CoordinationError, Outcome, canonical, fingerprint
from averon_import.services.ai_first.durable_dispatch import CALLER
from averon_import.services.ai_first.durable_job_contracts import PageOutcomeProjection
from averon_import.services.ai_first.durable_job_store import DurableJobStore
from averon_import.services.ai_first.orchestration import AdapterRequestError, PageExtractionRequest
from averon_import.services.ai_first.private_acl import secure_private_path
from test_ai_first_b34a_lifecycle import (
    case, offline_durable_mode, _runtime, _submit, _prepared, _page, _job, _attempt,
    _insert_attempt, _recovery_row, uuid5_hex,
)
from test_ai_first_durable_dispatch import image
from test_ai_first_qwen_vision_adapter import FakeTransport


def _intent(case, *, legacy=False):
    receipt = _submit(case)
    runtime = _runtime(case)
    backend = DurableJobStore(runtime.dispatcher.ledger, case.execution_store)
    claim = backend._claim_page_for_dispatch(case.actor, runtime.dispatcher._owner, receipt.job_id, 1)
    attempt_id = _insert_attempt(case, receipt, "intent")
    if not legacy:
        with sqlite3.connect(case.ledger.path) as connection:
            connection.execute("UPDATE durable_job_pages SET state='intent',attempt_id=?,revision=revision+1"
                " WHERE job_id=? AND page_number=1", (attempt_id, receipt.job_id))
    return receipt, runtime, attempt_id


def _extract(case, *, mode="normal", monkeypatch=None):
    receipt = _submit(case)
    runtime = _runtime(case)
    ledger, owner = runtime.dispatcher.ledger, runtime.dispatcher._owner
    backend = DurableJobStore(ledger, case.execution_store)
    claim = backend._claim_page_for_dispatch(case.actor, owner, receipt.job_id, 1)
    if mode == "legacy":
        monkeypatch.setattr(ledger, "record_job_outcome", lambda current_owner, outcome, **kwargs:
                            ledger.record_outcome(current_owner, outcome))
    elif mode == "crash":
        def crash(*args, **kwargs):
            raise CoordinationError("synthetic_crash_after_publication")
        monkeypatch.setattr(ledger, "record_job_outcome", crash)
    request = PageExtractionRequest("pdf-sha256:" + runtime.run.source_digest, 1, image(1),
        runtime.run.run_id, job_claim=claim)
    if mode == "crash":
        with pytest.raises(AdapterRequestError, match="durable_settlement_failed"):
            asyncio.run(runtime.adapter.extract(request))
    else:
        asyncio.run(runtime.adapter.extract(request))
    return receipt, runtime, claim.candidate_attempt_id


def _recover(case, runtime, *, batch_size=50, **proofs):
    evidence = runtime.dispatcher.evidence
    runtime.dispatcher.close()
    with case.ledger.dispatcher_for_jobs() as owner:
        return case.ledger.recover_unsettled(owner, evidence=evidence, batch_size=batch_size, **proofs)


def _rewrite_receipt(case, operation_id, mutate):
    """Simulate damaged immutable storage, restoring the exact schema afterwards."""
    with sqlite3.connect(case.ledger.path) as connection:
        connection.row_factory = sqlite3.Row
        row = dict(connection.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone())
        mutate(row)
        trigger = connection.execute("SELECT sql FROM sqlite_schema WHERE name='operations_no_update'").fetchone()[0]
        connection.execute("DROP TRIGGER operations_no_update")
        connection.execute("UPDATE operations SET kind=?,request_json=?,request_digest=?,result_json=?"
            " WHERE operation_id=?", (row["kind"], row["request_json"], row["request_digest"], row["result_json"], operation_id))
        connection.execute(trigger)


def _reseal(store, attempt_id, mutate):
    path = store.path(attempt_id)
    payload = json.loads(path.read_bytes())["payload"]
    mutate(payload)
    path.write_bytes(store._payload_bytes(payload))
    secure_private_path(path, directory=False)


@pytest.mark.parametrize("damage", ["request_digest", "owner_epoch", "body", "result_identity"])
def test_f1_real_reserve_receipt_corruption_never_proves_not_sent(case, damage):
    receipt, runtime, attempt_id = _intent(case)
    operation_id = _attempt(case.ledger.path, attempt_id)["operation_id"]
    def mutate(row):
        if damage == "request_digest":
            row["request_digest"] = "0" * 64
        elif damage == "body":
            request = json.loads(row["request_json"])
            request["page_number"] += 1
            row["request_json"], row["request_digest"] = canonical(request), fingerprint(request)
        else:
            result = json.loads(row["result_json"])
            result["owner_epoch" if damage == "owner_epoch" else "attempt_id"] = 999 if damage == "owner_epoch" else uuid4().hex
            row["result_json"] = canonical(result)
    _rewrite_receipt(case, operation_id, mutate)
    report = _recover(case, runtime)
    assert not report.clean
    assert _attempt(case.ledger.path, attempt_id)["state"] == "unknown"
    assert _job(case.ledger.path, receipt.job_id)["state"] == "blocked"


@pytest.mark.parametrize("missing", [False, True])
def test_f2_terminal_projection_restart_validates_or_downgrades_missing_final(case, missing):
    receipt, runtime, attempt_id = _extract(case)
    original = _attempt(case.ledger.path, attempt_id)
    if missing:
        runtime.dispatcher.evidence.path(attempt_id).unlink()
    report = _recover(case, runtime)
    assert report.clean
    assert _attempt(case.ledger.path, attempt_id) == original
    assert _page(case.ledger.path, receipt.job_id, 1)["state"] == ("failed" if missing else "completed")


@pytest.mark.parametrize("damage", ["invalid_final", "pending", "unsafe_root"])
def test_f3_invalid_or_pending_evidence_is_never_missing(case, monkeypatch, damage):
    receipt, runtime, attempt_id = _intent(case)
    store = runtime.dispatcher.evidence
    if damage == "unsafe_root":
        monkeypatch.setattr(store, "_verify", lambda: (_ for _ in ()).throw(CoordinationError("evidence_storage_replaced")))
    else:
        path = store.path(attempt_id)
        if damage == "pending":
            path = path.with_suffix(".pending")
        path.write_bytes(b'{"broken":true}')
        secure_private_path(path, directory=False)
    report = _recover(case, runtime)
    assert not report.clean
    assert _attempt(case.ledger.path, attempt_id)["state"] == "unknown"
    assert _page(case.ledger.path, receipt.job_id, 1)["state"] == "blocked"


def test_f4_timeout_atomically_projects_unknown_and_blocks_liability(case):
    def timeout(*args):
        raise TimeoutError("synthetic timeout")
    receipt = _submit(case)
    transport = FakeTransport(timeout)
    runtime = _runtime(case, transport=transport)
    ledger, owner = runtime.dispatcher.ledger, runtime.dispatcher._owner
    backend = DurableJobStore(ledger, case.execution_store)
    try:
        claim = backend._claim_page_for_dispatch(case.actor, runtime.dispatcher._owner, receipt.job_id, 1)
        with pytest.raises(AdapterRequestError):
            asyncio.run(runtime.adapter.extract(PageExtractionRequest(
                "pdf-sha256:" + runtime.run.source_digest, 1, image(1), runtime.run.run_id, job_claim=claim)))
        attempt_id = claim.candidate_attempt_id
        assert len(transport.calls) == 1
        assert _attempt(case.ledger.path, attempt_id)["state"] == "unknown"
        page = _page(case.ledger.path, receipt.job_id, 1)
        assert page["state"] == "unknown_outcome" and page["attempt_id"] == attempt_id
        assert _job(case.ledger.path, receipt.job_id)["state"] == "blocked"
        with sqlite3.connect(case.ledger.path) as connection:
            assert connection.execute("SELECT MIN(blocked) FROM billing_scopes").fetchone()[0] == 1
            assert connection.execute("SELECT MIN(blocked) FROM quota_scopes").fetchone()[0] == 1
            operation = connection.execute(
                "SELECT request_json,result_json FROM operations WHERE operation_id=?",
                (uuid5_hex(attempt_id),)).fetchone()
            payload = json.loads(operation[0])
            assert payload["page_projection"]["state"] == "unknown_outcome"

        # A confirmed post-gate timeout is accepted and its exact receipt can
        # be replayed without changing any B1/job/scope/receipt row.
        before = (
            _attempt(case.ledger.path, attempt_id),
            _page(case.ledger.path, receipt.job_id, 1),
            _job(case.ledger.path, receipt.job_id),
        )
        with sqlite3.connect(case.ledger.path) as connection:
            before_scopes = (
                connection.execute("SELECT * FROM billing_scopes ORDER BY scope_id").fetchall(),
                connection.execute("SELECT * FROM quota_scopes ORDER BY scope_id").fetchall(),
                connection.execute("SELECT * FROM operations ORDER BY operation_id").fetchall(),
            )
        outcome = Outcome(uuid5_hex(attempt_id), attempt_id,
            before[0]["request_digest"], payload["proof_or_evidence_digest"], "unknown", None)
        result = ledger.record_job_outcome(owner, outcome,
            job_claim=ledger.claim_for_attempt(owner, attempt_id), page=None)
        assert result == json.loads(operation[1])
        assert before == (
            _attempt(case.ledger.path, attempt_id),
            _page(case.ledger.path, receipt.job_id, 1),
            _job(case.ledger.path, receipt.job_id),
        )
        with sqlite3.connect(case.ledger.path) as connection:
            assert before_scopes == (
                connection.execute("SELECT * FROM billing_scopes ORDER BY scope_id").fetchall(),
                connection.execute("SELECT * FROM quota_scopes ORDER BY scope_id").fetchall(),
                connection.execute("SELECT * FROM operations ORDER BY operation_id").fetchall(),
            )
    finally:
        runtime.dispatcher.close()


def test_new_unknown_outcome_requires_post_gate_page_projection(case):
    receipt, runtime, attempt_id = _intent(case)
    ledger, owner = runtime.dispatcher.ledger, runtime.dispatcher._owner
    attempt_before = _attempt(case.ledger.path, attempt_id)
    page_before = _page(case.ledger.path, receipt.job_id, 1)
    job_before = _job(case.ledger.path, receipt.job_id)
    with sqlite3.connect(case.ledger.path) as connection:
        billing_before = connection.execute(
            "SELECT * FROM billing_scopes ORDER BY scope_id").fetchall()
        quota_before = connection.execute(
            "SELECT * FROM quota_scopes ORDER BY scope_id").fetchall()
        operations_before = connection.execute(
            "SELECT * FROM operations ORDER BY operation_id").fetchall()
    outcome = Outcome(uuid5_hex(attempt_id), attempt_id, attempt_before["request_digest"],
                      fingerprint(["pre-gate unknown", attempt_id]), "unknown", None)
    page_projection = PageOutcomeProjection(
        "unknown_outcome", "dispatch_unknown", 0, outcome.evidence_digest)
    try:
        assert page_before["state"] == "intent" and attempt_before["state"] == "intent"
        with pytest.raises(CoordinationError, match="unknown_outcome_unproven"):
            ledger.record_job_outcome(owner, outcome,
                job_claim=ledger.claim_for_attempt(owner, attempt_id), page=page_projection)
        assert attempt_before == _attempt(case.ledger.path, attempt_id)
        assert page_before == _page(case.ledger.path, receipt.job_id, 1)
        assert job_before == _job(case.ledger.path, receipt.job_id)
        with sqlite3.connect(case.ledger.path) as connection:
            assert billing_before == connection.execute(
                "SELECT * FROM billing_scopes ORDER BY scope_id").fetchall()
            assert quota_before == connection.execute(
                "SELECT * FROM quota_scopes ORDER BY scope_id").fetchall()
            assert operations_before == connection.execute(
                "SELECT * FROM operations ORDER BY operation_id").fetchall()
    finally:
        runtime.dispatcher.close()


def test_normal_unknown_settlement_uses_indexed_receipts_without_json_scan(case, monkeypatch):
    def timeout(*_args):
        raise TimeoutError("synthetic post-gate timeout")

    receipt = _submit(case)
    runtime = _runtime(case, transport=FakeTransport(timeout))
    ledger = runtime.dispatcher.ledger
    statements = []
    original_connection = ledger._connection

    @contextmanager
    def traced_connection():
        with original_connection() as connection:
            connection.set_trace_callback(statements.append)
            yield connection

    monkeypatch.setattr(ledger, "_connection", traced_connection)
    # Make an accidental JSON table scan observably expensive enough that this
    # remains a useful guard as the receipt history grows.
    with sqlite3.connect(case.ledger.path) as connection:
        connection.executemany(
            "INSERT INTO operations(operation_id,kind,request_digest,request_json,result_json,epoch,boot_id,created_ms)"
            " VALUES(?,?,?,?,?,?,?,?)",
            [(uuid4().hex, "outcome", "0" * 64, "{}", "{}", 0, "0" * 32, index)
             for index in range(256)],
        )
    try:
        backend = DurableJobStore(ledger, case.execution_store)
        claim = backend._claim_page_for_dispatch(
            case.actor, runtime.dispatcher._owner, receipt.job_id, 1)
        with pytest.raises(AdapterRequestError):
            asyncio.run(runtime.adapter.extract(PageExtractionRequest(
                "pdf-sha256:" + runtime.run.source_digest, 1, image(1),
                runtime.run.run_id, job_claim=claim)))
        assert _attempt(case.ledger.path, claim.candidate_attempt_id)["state"] == "unknown"
        assert _page(case.ledger.path, receipt.job_id, 1)["state"] == "unknown_outcome"
    finally:
        runtime.dispatcher.close()

    operation_queries = [statement for statement in statements
                         if "FROM OPERATIONS" in statement.upper()]
    assert operation_queries
    assert all("JSON_EXTRACT" not in statement.upper() for statement in operation_queries)
    assert all("WHERE OPERATION_ID=" in statement.upper() for statement in operation_queries)
    with sqlite3.connect(case.ledger.path) as connection:
        details = [row[3] for row in connection.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM operations WHERE operation_id=?",
            (uuid4().hex,)).fetchall()]
    assert any("SEARCH operations" in detail for detail in details), details
    assert not any("SCAN operations" in detail for detail in details), details


def test_f4_receipt_failure_rolls_back_all_financial_and_projection_writes(case, monkeypatch):
    receipt, runtime, attempt_id = _intent(case)
    ledger, owner = runtime.dispatcher.ledger, runtime.dispatcher._owner
    # This failure seam is after the send gate; model its durable page proof
    # explicitly so the pre-gate unknown guard does not mask receipt rollback.
    with sqlite3.connect(case.ledger.path) as connection:
        connection.execute("UPDATE durable_job_pages SET state='send_committed',revision=revision+1"
            " WHERE job_id=? AND page_number=1", (receipt.job_id,))
    before = _attempt(case.ledger.path, attempt_id), _page(case.ledger.path, receipt.job_id, 1), _job(case.ledger.path, receipt.job_id)
    monkeypatch.setattr(ledger, "_receipt", lambda *args: (_ for _ in ()).throw(CoordinationError("synthetic_crash")))
    try:
        with pytest.raises(CoordinationError, match="synthetic_crash"):
            ledger.record_job_outcome(owner, Outcome(uuid5_hex(attempt_id), attempt_id,
                before[0]["request_digest"], "1" * 64, "unknown", None),
                job_claim=ledger.claim_for_attempt(owner, attempt_id), page=None)
        assert before == (_attempt(case.ledger.path, attempt_id), _page(case.ledger.path, receipt.job_id, 1), _job(case.ledger.path, receipt.job_id))
        assert not any(item["blocked"] for item in ledger.snapshot()["billing"].values())
    finally:
        runtime.dispatcher.close()


@pytest.mark.parametrize("field", ["kind", "request_digest", "generation", "page_projection", "result_json"])
def test_f6_full_receipt_replay_rejects_corruption(case, field):
    receipt, runtime, attempt_id = _extract(case)
    ledger, owner = runtime.dispatcher.ledger, runtime.dispatcher._owner
    evidence = runtime.dispatcher.evidence.read(attempt_id)
    projection = ledger._evidence_page_projection(evidence)
    def mutate(row):
        if field == "kind":
            row["kind"] = "reserve"
        elif field == "request_digest":
            row["request_digest"] = "0" * 64
        elif field == "result_json":
            row["result_json"] = canonical({"attempt_id": uuid4().hex, "state": "terminal"})
        else:
            request = json.loads(row["request_json"])
            if field == "generation":
                request["generation"] += 1
            else:
                request["page_projection"]["result_bytes"] += 1
            row["request_json"], row["request_digest"] = canonical(request), fingerprint(request)
    _rewrite_receipt(case, uuid5_hex(attempt_id), mutate)
    before = _page(case.ledger.path, receipt.job_id, 1), _attempt(case.ledger.path, attempt_id)
    try:
        with pytest.raises(CoordinationError):
            ledger.record_job_outcome(owner, Outcome(**evidence["outcome"]),
                job_claim=ledger.claim_for_attempt(owner, attempt_id), page=projection)
        assert before == (_page(case.ledger.path, receipt.job_id, 1), _attempt(case.ledger.path, attempt_id))
    finally:
        runtime.dispatcher.close()


@pytest.mark.parametrize("field", ["generation", "owner_epoch", "claim_seq", "cancel_revision", "actual_units", "projection"])
def test_f6_changed_logical_payload_with_same_operation_conflicts(case, field):
    receipt, runtime, attempt_id = _extract(case)
    ledger, owner = runtime.dispatcher.ledger, runtime.dispatcher._owner
    payload = runtime.dispatcher.evidence.read(attempt_id)
    claim = ledger.claim_for_attempt(owner, attempt_id)
    outcome, projection = Outcome(**payload["outcome"]), ledger._evidence_page_projection(payload)
    if field in ("generation", "owner_epoch", "claim_seq", "cancel_revision"):
        claim = replace(claim, **{field: getattr(claim, field) + 1})
    elif field == "actual_units":
        outcome = replace(outcome, actual_units=(outcome.actual_units or 0) + 1)
    else:
        projection = replace(projection, result_bytes=projection.result_bytes + 1)
    before = _page(case.ledger.path, receipt.job_id, 1), _job(case.ledger.path, receipt.job_id)
    try:
        with pytest.raises(CoordinationError):
            ledger.record_job_outcome(owner, outcome, job_claim=claim, page=projection)
        assert before == (_page(case.ledger.path, receipt.job_id, 1), _job(case.ledger.path, receipt.job_id))
    finally:
        runtime.dispatcher.close()


@pytest.mark.parametrize("field", ["attempt", "owner_epoch", "operation_id", "proof_identity", "usage", "result_hash", "projection"])
def test_f7_resealed_evidence_never_overrides_b1_identity(case, monkeypatch, field):
    receipt, runtime, attempt_id = _extract(case, mode="crash", monkeypatch=monkeypatch)
    def mutate(payload):
        if field == "attempt":
            payload["attempt"]["input_tokens"] += 1
        elif field == "owner_epoch":
            payload["owner_epoch"] += 1
        elif field == "operation_id":
            payload["outcome"]["operation_id"] = uuid4().hex
        elif field == "projection":
            payload["settlement"]["page_state"] = "failed"
        else:
            proof = payload["proof"]
            if field == "proof_identity":
                proof["attempt"] = uuid4().hex
            elif field == "usage":
                proof["usage"] = None
            else:
                proof["result_sha256"] = "0" * 64
            payload["outcome"]["evidence_digest"] = fingerprint(proof)
    _reseal(runtime.dispatcher.evidence, attempt_id, mutate)
    report = _recover(case, runtime)
    assert not report.clean
    assert _attempt(case.ledger.path, attempt_id)["state"] == "unknown"
    assert _job(case.ledger.path, receipt.job_id)["state"] == "blocked"


def test_f7_crash_after_publication_recovers_once_with_original_epoch(case, monkeypatch):
    receipt, runtime, attempt_id = _extract(case, mode="crash", monkeypatch=monkeypatch)
    original_epoch = _attempt(case.ledger.path, attempt_id)["owner_epoch"]
    evidence = runtime.dispatcher.evidence
    report = _recover(case, runtime)
    assert report.clean and report.settled == (receipt.job_id,)
    before = _attempt(case.ledger.path, attempt_id), _page(case.ledger.path, receipt.job_id, 1), _job(case.ledger.path, receipt.job_id)
    assert before[0]["owner_epoch"] == original_epoch and before[0]["state"] == "terminal"
    with case.ledger.dispatcher_for_jobs() as owner:
        case.ledger.recover_unsettled(owner, evidence=evidence)
        case.ledger.recover_unsettled(owner, evidence=evidence)
    assert before == (_attempt(case.ledger.path, attempt_id), _page(case.ledger.path, receipt.job_id, 1), _job(case.ledger.path, receipt.job_id))


@pytest.mark.parametrize("damage", [None, "attempt", "projection", "outcome_receipt"])
def test_f8_r27_requires_full_matching_historical_evidence(case, monkeypatch, damage):
    receipt, runtime, attempt_id = _extract(case, mode="legacy", monkeypatch=monkeypatch)
    before = _attempt(case.ledger.path, attempt_id)
    if damage in ("attempt", "projection"):
        def mutate(payload):
            if damage == "attempt":
                payload["attempt"]["claim_seq"] += 1
            else:
                payload["settlement"]["result_bytes"] += 1
        _reseal(runtime.dispatcher.evidence, attempt_id, mutate)
    elif damage == "outcome_receipt":
        _rewrite_receipt(case, uuid5_hex(attempt_id), lambda row: row.update(request_digest="0" * 64))
    report = _recover(case, runtime)
    assert report.clean == (damage is None)
    assert _attempt(case.ledger.path, attempt_id) == before
    assert _page(case.ledger.path, receipt.job_id, 1)["state"] == ("completed" if damage is None else "blocked")


@pytest.mark.parametrize("state", [None, "unknown", "terminal", "invalid_digest", "noncanonical_id"])
def test_f9_r30_investigates_unexpected_real_outcome_receipt(case, state):
    receipt, runtime, attempt_id = _intent(case, legacy=True)
    ledger, owner = runtime.dispatcher.ledger, runtime.dispatcher._owner
    facts = _attempt(case.ledger.path, attempt_id)
    if state is not None:
        operation_id = uuid4().hex if state == "noncanonical_id" else uuid5_hex(attempt_id)
        ledger.record_outcome(owner, Outcome(operation_id, attempt_id, facts["request_digest"],
            "1" * 64, "unknown" if state != "terminal" else "terminal", None))
        if state == "terminal":
            # A contradictory on-disk fact, with exact schema restored.
            with sqlite3.connect(case.ledger.path) as connection:
                trigger = connection.execute("SELECT sql FROM sqlite_schema WHERE name='attempts_terminal'").fetchone()[0]
                connection.execute("DROP TRIGGER attempts_terminal")
                connection.execute("UPDATE attempts SET state='unknown',ended_ms=NULL,ended_boot_id=NULL"
                    " WHERE attempt_id=?", (attempt_id,))
                connection.execute(trigger)
        elif state == "invalid_digest":
            _rewrite_receipt(case, uuid5_hex(attempt_id), lambda row: row.update(request_digest="0" * 64))
    else:
        with ledger._transaction(owner) as (connection, _stamp, _meta):
            ledger._block_attempt(connection, attempt_id)
            connection.execute("UPDATE attempts SET state='unknown' WHERE attempt_id=?", (attempt_id,))
    before = _attempt(case.ledger.path, attempt_id)
    with sqlite3.connect(case.ledger.path) as connection:
        operations = connection.execute("SELECT * FROM operations ORDER BY operation_id").fetchall()
    report = _recover(case, runtime)
    assert report.clean == (state in (None, "unknown"))
    assert _attempt(case.ledger.path, attempt_id) == before
    assert _page(case.ledger.path, receipt.job_id, 1)["state"] == "blocked"
    with sqlite3.connect(case.ledger.path) as connection:
        assert connection.execute("SELECT * FROM operations ORDER BY operation_id").fetchall() == operations


@pytest.mark.parametrize("authorization", [None, 1000000])
def test_f10_null_or_future_authorization_keeps_startup_closed(case, authorization):
    receipt = _submit(case)
    runtime = _runtime(case)
    backend = DurableJobStore(runtime.dispatcher.ledger, case.execution_store)
    backend._claim_page_for_dispatch(case.actor, runtime.dispatcher._owner, receipt.job_id, 1)
    with sqlite3.connect(case.ledger.path) as connection:
        connection.execute("UPDATE durable_jobs SET authorized_owner_epoch=? WHERE job_id=?", (authorization, receipt.job_id))
    try:
        startup = runtime.dispatcher.startup_recovery()
        assert not startup["admission_open"]
        assert startup["adoption"].quarantined
        assert startup["barrier"]["unauthorized"] == (receipt.job_id,)
        assert _job(case.ledger.path, receipt.job_id)["authorized_owner_epoch"] == authorization
        with pytest.raises(CoordinationError, match="startup_admission_closed"):
            backend._claim_page_for_dispatch(case.actor, runtime.dispatcher._owner, receipt.job_id, 2)
        token = CALLER.set(runtime.adapter._caller)
        try:
            with pytest.raises(CoordinationError, match="startup_admission_closed"):
                runtime.dispatcher.call(runtime.client, 1, "1" * 64, runtime.adapter.estimate(image(1)))
        finally:
            CALLER.reset(token)
    finally:
        runtime.dispatcher.close()


@pytest.mark.parametrize("damage", [None, "digest", "revision", "foreign_owner", "pending", "missing_claim_revision", "missing_provenance"])
def test_f8_r25_requires_exact_cancel_winner_and_no_conflicting_evidence(case, damage):
    receipt, runtime, attempt_id = _intent(case, legacy=True)
    ledger, owner = runtime.dispatcher.ledger, runtime.dispatcher._owner
    backend = DurableJobStore(ledger, case.execution_store)
    cancelled = backend.cancel(case.actor, receipt.job_id, uuid4().hex,
                               _job(case.ledger.path, receipt.job_id)["revision"])
    facts = _attempt(case.ledger.path, attempt_id)
    ledger.record_outcome(owner, Outcome(uuid5_hex(attempt_id), attempt_id, facts["request_digest"],
        "1" * 64, "not_sent", None))
    with sqlite3.connect(case.ledger.path) as connection:
        connection.execute("UPDATE durable_job_pages SET state='cancelled',safe_code='cancelled',"
            "revision=revision+1 WHERE job_id=? AND page_number=1", (receipt.job_id,))
        if damage in ("digest", "revision", "foreign_owner"):
            trigger = connection.execute("SELECT sql FROM sqlite_schema WHERE name='durable_job_commands_no_update'").fetchone()[0]
            connection.execute("DROP TRIGGER durable_job_commands_no_update")
            if damage == "digest":
                connection.execute("UPDATE durable_job_commands SET request_digest=? WHERE operation_id=?",
                    ("0" * 64, cancelled.operation_id))
            elif damage == "foreign_owner":
                connection.execute("UPDATE durable_job_commands SET owner_id='foreign' WHERE operation_id=?",
                    (cancelled.operation_id,))
            else:
                payload = asdict(cancelled)
                payload["revision"] += 1
                connection.execute("UPDATE durable_job_commands SET receipt_json=? WHERE operation_id=?",
                    (canonical(payload), cancelled.operation_id))
            connection.execute(trigger)
    if damage == "pending":
        path = runtime.dispatcher.evidence.path(attempt_id).with_suffix(".pending")
        path.write_bytes(b"unresolved")
        secure_private_path(path, directory=False)
    elif damage == "missing_claim_revision":
        def legacy_reserve(row):
            result = json.loads(row["result_json"])
            row["result_json"] = canonical({key: result[key] for key in ("attempt_id", "owner_epoch")})
        _rewrite_receipt(case, facts["operation_id"], legacy_reserve)
    before = _attempt(case.ledger.path, attempt_id)
    # A synthetic trusted deployment attestation for the historical contract.
    # Default startup has no such authority and must quarantine this case.
    proof = None if damage == "missing_provenance" else lambda row: row["job_id"] == receipt.job_id
    report = _recover(case, runtime, legacy_cancel_proof=proof)
    assert report.clean == (damage is None)
    assert _attempt(case.ledger.path, attempt_id) == before
    page = _page(case.ledger.path, receipt.job_id, 1)
    assert page["state"] == ("cancelled" if damage is None else "blocked")
    assert page["attempt_id"] == attempt_id


@pytest.mark.parametrize("bad_first", [False, True])
def test_f5_keyset_scan_reaches_recoverable_page_after_fifty_stable_pairs(tmp_path, bad_first):
    from b32_test_support import make_case, close_case
    value = make_case(tmp_path / "large", pages=53)
    runtime = None
    try:
        receipt = _submit(value)
        runtime = _runtime(value)
        backend = DurableJobStore(runtime.dispatcher.ledger, value.execution_store)
        for number in range(1, 54):
            backend._claim_page_for_dispatch(value.actor, runtime.dispatcher._owner, receipt.job_id, number)
            attempt_id = _insert_attempt(value, receipt, "not_sent" if number < 53 else "intent", page=number)
            with sqlite3.connect(value.ledger.path) as connection:
                connection.execute("UPDATE durable_job_pages SET attempt_id=?,state=?,safe_code=?,"
                    "revision=revision+1 WHERE job_id=? AND page_number=?", (attempt_id,
                    "failed" if number < 53 else "intent", "not_sent_pre_gate" if number < 53 else None,
                    receipt.job_id, number))
        if bad_first:
            first = _page(value.ledger.path, receipt.job_id, 1)["attempt_id"]
            _rewrite_receipt(value, uuid5_hex(first), lambda row: row.update(request_digest="0" * 64))
        last = attempt_id
        evidence = runtime.dispatcher.evidence
        report = _recover(value, runtime, batch_size=50)
        runtime = None
        assert report.clean == (not bad_first)
        assert _attempt(value.ledger.path, last)["state"] == "not_sent"
        before = _attempt(value.ledger.path, last), _page(value.ledger.path, receipt.job_id, 53)
        with value.ledger.dispatcher_for_jobs() as owner:
            value.ledger.recover_unsettled(owner, evidence=evidence, batch_size=7)
        assert before == (_attempt(value.ledger.path, last), _page(value.ledger.path, receipt.job_id, 53))
    finally:
        if runtime is not None:
            runtime.dispatcher.close()
        close_case(value)


def test_f7_failed_independent_final_reread_preserves_pending(case, monkeypatch):
    receipt, runtime, attempt_id = _extract(case, mode="crash", monkeypatch=monkeypatch)
    store = runtime.dispatcher.evidence
    payload = store.read(attempt_id)
    final = store.path(attempt_id)
    pending = final.with_suffix(".pending")
    pending.write_bytes(final.read_bytes())
    secure_private_path(pending, directory=False)
    final.unlink()
    original = store._validate_payload
    def fail_final(raw, identity):
        if final.exists():
            raise CoordinationError("synthetic_final_reread_failure")
        return original(raw, identity)
    monkeypatch.setattr(store, "_validate_payload", fail_final)
    from averon_import.services.ai_first.coordination_contracts import Attempt, Binding
    from averon_import.services.ai_first.orchestration import AdapterPageResult
    raw = dict(payload["attempt"])
    raw["binding"] = Binding(**{**raw["binding"], "quota_scope_ids": tuple(raw["binding"]["quota_scope_ids"])})
    raw["quota_revisions"] = tuple(tuple(pair) for pair in raw["quota_revisions"])
    try:
        with pytest.raises(CoordinationError, match="synthetic_final_reread_failure"):
            store.write(Attempt(**raw), payload["owner_epoch"], AdapterPageResult.model_validate(payload["result"]),
                Outcome(**payload["outcome"]), payload["proof"], payload["settlement"])
        assert pending.exists() and final.exists()
    finally:
        runtime.dispatcher.close()


@pytest.mark.parametrize("valid", [False, True])
def test_f7_startup_promotes_pending_only_after_binding_it_to_b1(case, monkeypatch, valid):
    receipt, runtime, attempt_id = _extract(case, mode="crash", monkeypatch=monkeypatch)
    store = runtime.dispatcher.evidence
    if not valid:
        _reseal(store, attempt_id, lambda payload: payload.update(owner_epoch=payload["owner_epoch"] + 1))
    final = store.path(attempt_id)
    pending = final.with_suffix(".pending")
    final.rename(pending)
    runtime.dispatcher.close()
    next_runtime = _runtime(case)
    try:
        assert next_runtime.dispatcher.startup["admission_open"] == valid
        assert final.exists() == valid
        assert pending.exists() == (not valid)
        assert _attempt(case.ledger.path, attempt_id)["state"] == ("terminal" if valid else "unknown")
    finally:
        next_runtime.dispatcher.close()


def test_f6_recovery_pre_gate_receipt_is_exact_replay_under_next_owner(case):
    receipt, runtime, attempt_id = _intent(case)
    evidence = runtime.dispatcher.evidence
    _recover(case, runtime)
    before = _attempt(case.ledger.path, attempt_id), _page(case.ledger.path, receipt.job_id, 1), _job(case.ledger.path, receipt.job_id)
    outcome = Outcome(uuid5_hex(attempt_id), attempt_id, before[0]["request_digest"],
                      before[0]["evidence_digest"], "not_sent", None)
    with case.ledger.dispatcher_for_jobs() as owner:
        claim = case.ledger.claim_for_attempt(owner, attempt_id)
        result1 = case.ledger.record_job_outcome(owner, outcome, job_claim=claim, page=None)
        result2 = case.ledger.record_job_outcome(owner, outcome, job_claim=claim, page=None)
        assert result1 == result2
        assert case.ledger.recover_unsettled(owner, evidence=evidence).clean
    assert before == (_attempt(case.ledger.path, attempt_id), _page(case.ledger.path, receipt.job_id, 1), _job(case.ledger.path, receipt.job_id))


def test_f10_startup_exception_revokes_previously_open_admission(case, monkeypatch):
    runtime = _runtime(case)
    try:
        assert runtime.dispatcher._admission_open
        monkeypatch.setattr(runtime.dispatcher.evidence, "recover_publication", lambda **kwargs:
            (_ for _ in ()).throw(CoordinationError("evidence_storage_replaced")))
        with pytest.raises(CoordinationError, match="evidence_storage_replaced"):
            runtime.dispatcher.startup_recovery()
        assert not runtime.dispatcher._admission_open
    finally:
        runtime.dispatcher.close()


@pytest.mark.parametrize("late", ["invalid", "valid"])
def test_stable_unknown_with_late_evidence_is_read_only_b6_input(case, monkeypatch, late):
    receipt, runtime, attempt_id = _extract(case, mode="crash", monkeypatch=monkeypatch)
    ledger, owner = runtime.dispatcher.ledger, runtime.dispatcher._owner
    facts = _attempt(case.ledger.path, attempt_id)
    # Restore the real writer after the injected crash at the publication seam.
    monkeypatch.setattr(ledger, "record_job_outcome", ledger.__class__.record_job_outcome.__get__(ledger))
    ledger.record_job_outcome(owner, Outcome(uuid5_hex(attempt_id), attempt_id, facts["request_digest"],
        "1" * 64, "unknown", None), job_claim=ledger.claim_for_attempt(owner, attempt_id), page=None)
    if late == "invalid":
        path = runtime.dispatcher.evidence.path(attempt_id)
        path.write_bytes(b"corrupt late evidence")
    before = _attempt(case.ledger.path, attempt_id), _page(case.ledger.path, receipt.job_id, 1), _job(case.ledger.path, receipt.job_id)
    _recover(case, runtime)
    assert before == (_attempt(case.ledger.path, attempt_id), _page(case.ledger.path, receipt.job_id, 1), _job(case.ledger.path, receipt.job_id))


@pytest.mark.parametrize("state", ["not_sent", "unknown"])
def test_f1_accepts_real_legacy_b2_reserve_and_outcome_formats(case, state):
    from uuid import UUID, uuid5
    from averon_import.services.ai_first.coordination_contracts import Attempt
    from averon_import.services.ai_first.durable_dispatch import reserve_units
    from averon_import.services.ai_first.durable_job_store import _PAGE_NAMESPACE
    runtime = _runtime(case)
    ledger, owner = runtime.dispatcher.ledger, runtime.dispatcher._owner
    attempt_id = uuid5(_PAGE_NAMESPACE, f"{runtime.run.run_id}:1:1").hex
    item = Attempt(uuid5(UUID(attempt_id), "reserve").hex, attempt_id, runtime.run.run_id,
        1, 1, 1, case.financial.binding, 1,
        tuple((scope, 1) for scope in case.financial.binding.quota_scope_ids),
        "1" * 64, 1, 1, reserve_units(case.financial.config.pricing, 1, 1))
    # No durable job exists yet: this invokes the unchanged real B2 reserve writer.
    ledger.reserve(owner, item)
    if state == "not_sent":
        ledger.record_outcome(owner, Outcome(uuid5_hex(attempt_id), attempt_id, item.request_digest,
            "2" * 64, "not_sent", None))
    else:
        with ledger._transaction(owner) as (connection, _stamp, _meta):
            ledger._block_attempt(connection, attempt_id)
            connection.execute("UPDATE attempts SET state='unknown' WHERE attempt_id=?", (attempt_id,))
    receipt = _submit(case)
    with sqlite3.connect(case.ledger.path) as connection:
        connection.execute("UPDATE durable_jobs SET state='running',authorized_owner_epoch=?,revision=revision+1"
            " WHERE job_id=?", (owner.epoch, receipt.job_id))
        connection.execute("UPDATE durable_job_pages SET state='claimed',claim_seq=1,owner_epoch=?,"
            "revision=revision+1 WHERE job_id=? AND page_number=1", (owner.epoch, receipt.job_id))
        reserve = connection.execute("SELECT request_json,result_json FROM operations WHERE operation_id=?",
            (item.operation_id,)).fetchone()
        assert reserve == (canonical(asdict(item)), canonical({"attempt_id": attempt_id, "owner_epoch": owner.epoch}))
        operations = connection.execute("SELECT * FROM operations ORDER BY operation_id").fetchall()
    before = _attempt(case.ledger.path, attempt_id)
    report = _recover(case, runtime)
    assert report.clean and report.repaired == (receipt.job_id,)
    assert _page(case.ledger.path, receipt.job_id, 1)["state"] == ("failed" if state == "not_sent" else "blocked")
    assert _attempt(case.ledger.path, attempt_id) == before
    with sqlite3.connect(case.ledger.path) as connection:
        assert connection.execute("SELECT * FROM operations ORDER BY operation_id").fetchall() == operations


@pytest.mark.parametrize("field", ["candidate_attempt_id", "claim_seq", "owner_epoch"])
def test_f9_r30_unproven_page_identity_blocks_without_guessing_attachment(case, field):
    receipt, runtime, attempt_id = _intent(case, legacy=True)
    ledger, owner = runtime.dispatcher.ledger, runtime.dispatcher._owner
    with ledger._transaction(owner) as (connection, _stamp, _meta):
        ledger._block_attempt(connection, attempt_id)
        connection.execute("UPDATE attempts SET state='unknown' WHERE attempt_id=?", (attempt_id,))
    before = _attempt(case.ledger.path, attempt_id)
    with sqlite3.connect(case.ledger.path) as connection:
        trigger = connection.execute("SELECT sql FROM sqlite_schema WHERE name='durable_page_identity'").fetchone()[0]
        connection.execute("DROP TRIGGER durable_page_identity")
        value = uuid4().hex if field == "candidate_attempt_id" else (2 if field == "claim_seq" else owner.epoch - 1)
        connection.execute(f"UPDATE durable_job_pages SET {field}=?,revision=revision+1"
            " WHERE job_id=? AND page_number=1", (value, receipt.job_id))
        connection.execute(trigger)
    report = _recover(case, runtime)
    assert not report.clean
    page = _page(case.ledger.path, receipt.job_id, 1)
    assert page["state"] == "blocked" and page["attempt_id"] is None
    assert _job(case.ledger.path, receipt.job_id)["state"] == "blocked"
    assert _attempt(case.ledger.path, attempt_id) == before
