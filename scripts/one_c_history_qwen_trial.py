"""P4.6 controlled real-Qwen validation trial.

This module prepares and (after a separate owner decision) runs a bounded trial of
the real structural-Qwen path on three synthetic 1C purchase-history workbooks.

Guarantees on the ``live`` path:

* at most ``MAX_PHYSICAL_REQUESTS`` physical HTTP requests for the whole trial,
  counted at ``urllib.request.urlopen`` (so auth-scheme retries also count);
* a wall-clock trial deadline checked before every physical request;
* a separate API key, fixed model, capped input bytes and output tokens;
* a preflight money envelope that must be confirmable from an external limit;
* immediate stop on any unexpected result.

``dry-run`` uses a fake provider and a network-blocking transport; it proves the
plumbing and the frozen expectations without any external call.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import UploadFile

from averon_import.ai.config import ProviderSettings
from averon_import.ai.provider import OpenAICompatibleProvider
from averon_import.services.one_c_history.models import (
    ImportMappingRequest,
    StructurePlanCandidateRequest,
    StructurePlanConfirmationRequest,
)
from averon_import.services.one_c_history.repository import OneCHistoryRepository
from averon_import.services.one_c_history.service import OneCHistoryImportService
from averon_import.services.one_c_history.structure_plan import (
    PLAN_MAX_BYTES,
    QWEN_MAX_OUTPUT_TOKENS,
    QWEN_REQUEST_MAX_BYTES,
    QWEN_SHEET_IDENTIFIER,
    QWEN_SOCKET_TIMEOUT_SECONDS,
    interpretation_plan_sha256,
)
from averon_import.services.one_c_history.xlsx_import import PARSER_VERSION
from averon_import.services.sourcing.models import ProductIntent
from averon_import.services.sourcing.providers.one_c_history import OneCHistoryProvider
from scripts.one_c_history_benchmark import _workbook_bytes
from scripts.one_c_history_qwen_suggestion import recheck_confirmed_interpretation_plan


TRIAL_VERSION = 1
MAX_PHYSICAL_REQUESTS = 2
DEFAULT_TRIAL_SECONDS = 900
MAX_TRIAL_SECONDS = 1800
CONFIRMATION_TOKEN = "I_ACCEPT_REAL_CHARGES"
OWNER_KEY = "id:p4-6-trial"
ACTOR = {"user_id": "p4-6-trial", "username": "p4-6-trial", "role": "user"}
PRICE_LIMIT_KEYS = (
    "AVERON_QWEN_TRIAL_KEY_LIMIT_RUB",
    "AVERON_QWEN_TRIAL_SPENT_RUB",
    "AVERON_QWEN_TRIAL_PRICE_IN_RUB_PER_1K",
    "AVERON_QWEN_TRIAL_PRICE_OUT_RUB_PER_1K",
)


class TrialError(RuntimeError):
    """A safe, user-facing trial failure (never contains secrets)."""


class TrialStop(TrialError):
    """Raised when a hard trial guard (count, deadline, size) is hit."""


def _cell_ref(column: int, row: int) -> str:
    letters = ""
    value = column
    while value:
        value, remainder = divmod(value - 1, 26)
        letters = chr(65 + remainder) + letters
    return f"{letters}{row}"


def _mapping(field_name: str, column: int, row: int) -> dict[str, Any]:
    return {
        "field": field_name,
        "column_index": column,
        "evidence_cell_refs": [_cell_ref(column, row)],
    }


# ---------------------------------------------------------------------------
# Synthetic documents (no user workbooks are stored or read).

KNOWN_FLAT_GRID = [
    [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС",
        "Сумма с НДС", "Дата документа", "Тип документа", "Документ прихода",
        "Контрагент", "Валюта", "Ссылка на документ", "Номер строки", "Артикул",
    ],
    [
        "KNOWN-1", "Клапан М-500", "шт", 2, 10, 20, "2026-08-01",
        "Поступление товаров и услуг", "Поступление №known", "Поставщик", "RUB",
        "DOC-KNOWN", 1, "ART-KNOWN",
    ],
]

GROUPED_REORDERED_GRID = [
    ["Код номенклатуры", "Наименование позиции", "Ед. изм.", None, None, None, None, None, None, None],
    [None, None, None, "Кол-во, шт.", "Цена за единицу", "Итог суммы", "Валюта",
     "Дата документа", "Тип документа", "Документ прихода"],
    ["ART-1", "Клапан серия А", "шт", None, None, None, None, None, None, None],
    [None, None, None, 2, 100, 200, "RUB", "2026-08-01", "Поступление товаров и услуг", "ПН-1"],
    [None, "Ед. изм.", "Наименование позиции", "Код номенклатуры", None, None, None, None, None, None],
    ["Документ прихода", "Дата документа", "Тип документа", "Валюта",
     "Кол-во, шт.", "Цена за единицу", "Итог суммы", None, None, None],
    [None, "шт", "Шайба усиленная", "WASH-1", None, None, None, None, None, None],
    ["ПН-2", "2026-08-02", "Поступление товаров и услуг", "RUB", 5, 500, 2500, None, None, None],
]

AMBIGUOUS_SUMMARY_GRID = [
    ["Цена", "Сумма"],
    [10, 20],
    [12, 36],
]

GROUPED_REORDERED_REGIONS = [
    {
        "region_id": "grouped-a", "start_row": 1, "end_row": 4,
        "start_column": 1, "end_column": 10, "layout_type": "hierarchical_grouped",
        "group_header_rows": [1], "event_header_rows": [2],
        "group_fields": {"item_code": 1, "item_name": 2, "unit": 3},
        "event_fields": {
            "quantity": 4, "reported_unit_price_gross": 5, "amount_gross": 6, "currency": 7,
            "document_date": 8, "document_type": 9, "document_reference": 10,
        },
    },
    {
        "region_id": "grouped-b", "start_row": 5, "end_row": 8,
        "start_column": 1, "end_column": 10, "layout_type": "hierarchical_grouped",
        "group_header_rows": [5], "event_header_rows": [6],
        "group_fields": {"unit": 2, "item_name": 3, "item_code": 4},
        "event_fields": {
            "document_reference": 1, "document_date": 2, "document_type": 3, "currency": 4,
            "quantity": 5, "reported_unit_price_gross": 6, "amount_gross": 7,
        },
    },
]


def _spec(grid: list[list[object]]) -> dict[str, Any]:
    return {"workbook": {"sheets": [{"name": "TDSheet", "grid": grid}]}}


def _response_regions(regions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for region in regions:
        group_rows = list(region["group_header_rows"])
        event_rows = list(region["event_header_rows"])
        result.append({
            "region_id": region["region_id"],
            "start_row": region["start_row"],
            "end_row": region["end_row"],
            "start_column": region["start_column"],
            "end_column": region["end_column"],
            "layout_type": region["layout_type"],
            "group_header_rows": group_rows,
            "event_header_rows": event_rows,
            "group_field_mappings": [
                _mapping(field, column, group_rows[-1])
                for field, column in region["group_fields"].items()
            ] if group_rows else [],
            "event_field_mappings": [
                _mapping(field, column, event_rows[-1])
                for field, column in region["event_fields"].items()
            ],
        })
    return result


# Frozen expectations. They are set before any model answer and must not be
# changed after a real response is received.
EXPECTED: dict[str, dict[str, Any]] = {
    "A_known_flat": {
        "file": "A_known_flat.xlsx",
        "description": "Known flat TDSheet: deterministic import, zero AI requests.",
        "structure_plan_required": False,
        "mapping_required": False,
        "ai_requests": 0,
        "expected_events": [{
            "source_row": 2, "item_code": "KNOWN-1", "item_name": "Клапан М-500",
            "raw_unit": "шт", "quantity": "2", "reported_unit_price": "10",
            "amount": "20", "currency_code": "RUB", "group_source_row": None,
            "event_source_cells": {
                "quantity": "D2", "reported_unit_price_gross": "E2", "amount_gross": "F2",
                "document_date": "G2", "document_type": "H2", "document_reference": "I2",
                "counterparty": "J2", "currency": "K2",
            },
        }],
        "ledger_roles": {"1": "header", "2": "event"},
        "lookup": {"outcome": "SAFE_MATCH", "price": "10"},
        "snapshot_activation_allowed": True,
    },
    "B_grouped_reordered": {
        "file": "B_grouped_reordered.xlsx",
        "description": (
            "Unknown but interpretable grouped report: two sequential sections, "
            "multi-row headers, reordered identity and event columns."
        ),
        "structure_plan_required": True,
        "mapping_required": True,
        "ai_requests": 1,
        "regions": GROUPED_REORDERED_REGIONS,
        "expected_events": [
            {
                "source_row": 4, "region_id": "grouped-a", "item_code": "ART-1",
                "item_name": "Клапан серия А", "raw_unit": "шт", "quantity": "2",
                "reported_unit_price": "100", "effective_unit_price": "100",
                "amount": "200", "price_usable": True, "financial_price_usable": False,
                "currency_code": "RUB", "operation_kind": "receipt", "group_source_row": 3,
                "event_source_cells": {
                    "quantity": "D4", "reported_unit_price_gross": "E4", "amount_gross": "F4",
                    "currency": "G4", "document_date": "H4", "document_type": "I4",
                    "document_reference": "J4",
                },
                "group_source_cells": {"item_code": "A3", "item_name": "B3", "unit": "C3"},
            },
            {
                "source_row": 8, "region_id": "grouped-b", "item_code": "WASH-1",
                "item_name": "Шайба усиленная", "raw_unit": "шт", "quantity": "5",
                "reported_unit_price": "500", "effective_unit_price": "500",
                "amount": "2500", "price_usable": True, "financial_price_usable": False,
                "currency_code": "RUB", "operation_kind": "receipt", "group_source_row": 7,
                "event_source_cells": {
                    "quantity": "E8", "reported_unit_price_gross": "F8", "amount_gross": "G8",
                    "currency": "D8", "document_date": "B8", "document_type": "C8",
                    "document_reference": "A8",
                },
                "group_source_cells": {"item_code": "D7", "item_name": "C7", "unit": "B7"},
            },
        ],
        "ledger_roles": {
            "1": "header", "2": "header", "3": "group", "4": "event",
            "5": "header", "6": "header", "7": "group", "8": "event",
        },
        "lookup": {"outcome": "REVIEW", "price": None},
        "snapshot_activation_allowed": True,
    },
    "C_ambiguous_summary": {
        "file": "C_ambiguous_summary.xlsx",
        "description": (
            "Semantically ambiguous totals summary with only price/amount headings "
            "and no item identity; no structurally valid purchase plan exists."
        ),
        "structure_plan_required": True,
        "mapping_required": True,
        "ai_requests": 1,
        "regions": None,
        "expected_status": "rejected",
        "expected_events": [],
        "ledger_roles": {},
        "snapshot_activation_allowed": False,
    },
}

CASE_IDS = ("A_known_flat", "B_grouped_reordered", "C_ambiguous_summary")
_CASE_GRIDS = {
    "A_known_flat": KNOWN_FLAT_GRID,
    "B_grouped_reordered": GROUPED_REORDERED_GRID,
    "C_ambiguous_summary": AMBIGUOUS_SUMMARY_GRID,
}


def document_bytes(case_id: str) -> bytes:
    return _workbook_bytes(_spec(_CASE_GRIDS[case_id]))


def expectations() -> dict[str, Any]:
    return {
        "trial_version": TRIAL_VERSION,
        "max_physical_requests": MAX_PHYSICAL_REQUESTS,
        "documents": EXPECTED,
    }


def _fake_response(case_id: str, source_sha256: str) -> dict[str, Any]:
    if case_id == "B_grouped_reordered":
        return {
            "sheet_name": QWEN_SHEET_IDENTIFIER,
            "regions": _response_regions(GROUPED_REORDERED_REGIONS),
        }
    if case_id == "C_ambiguous_summary":
        # A confident but unprovable claim: item identity in a price column.
        return {
            "sheet_name": QWEN_SHEET_IDENTIFIER,
            "regions": [{
                "region_id": "summary", "start_row": 1, "end_row": 3,
                "start_column": 1, "end_column": 2, "layout_type": "flat",
                "group_header_rows": [], "event_header_rows": [1],
                "group_field_mappings": [],
                "event_field_mappings": [
                    _mapping("item_name", 1, 1), _mapping("amount_gross", 2, 1),
                ],
            }],
        }
    raise TrialError(f"no fake response for {case_id}")


# ---------------------------------------------------------------------------
# Hard physical-request guard (counts auth retries too).


@dataclass
class RequestRecord:
    index: int
    started_at: float
    body_bytes: int
    model: str | None
    outcome: str


class PhysicalRequestGuard:
    """Wrap ``urllib.request.urlopen`` with a hard count, deadline and size cap."""

    def __init__(
        self,
        *,
        limit: int = MAX_PHYSICAL_REQUESTS,
        seconds: float = DEFAULT_TRIAL_SECONDS,
        max_request_bytes: int = QWEN_REQUEST_MAX_BYTES,
        transport: Callable[..., Any] | None = None,
        stop_file: Path | None = None,
    ) -> None:
        self.limit = int(limit)
        self.seconds = float(seconds)
        self.max_request_bytes = int(max_request_bytes)
        self.transport = transport or urllib.request.urlopen
        self.stop_file = stop_file
        self.started_at = time.monotonic()
        self.deadline = self.started_at + self.seconds
        self.records: list[RequestRecord] = []
        self.stopped_reason: str | None = None
        self._lock = threading.Lock()
        self._installed = False
        self._previous: Callable[..., Any] | None = None

    def __enter__(self) -> "PhysicalRequestGuard":
        self._previous = urllib.request.urlopen
        urllib.request.urlopen = self._guarded  # type: ignore[assignment]
        self._installed = True
        return self

    def __exit__(self, *exc_info: object) -> bool:
        if self._installed and self._previous is not None:
            urllib.request.urlopen = self._previous  # type: ignore[assignment]
        self._installed = False
        return False

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def _guarded(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            if self.stopped_reason is not None:
                raise TrialStop(f"trial already stopped: {self.stopped_reason}")
            if self.stop_file is not None and self.stop_file.exists():
                self.stopped_reason = "stop_file_present"
                raise TrialStop("stop file present")
            if len(self.records) >= self.limit:
                self.stopped_reason = "physical_request_cap"
                raise TrialStop("physical request cap reached")
            if time.monotonic() >= self.deadline:
                self.stopped_reason = "trial_deadline"
                raise TrialStop("trial deadline reached")
            body = getattr(request, "data", b"") or b""
            if len(body) > self.max_request_bytes:
                self.stopped_reason = "request_bytes_exceeded"
                raise TrialStop("request exceeds the frozen input budget")
            model = None
            try:
                model = json.loads(body.decode("utf-8")).get("model")
            except Exception:
                model = None
            record = RequestRecord(
                index=len(self.records) + 1,
                started_at=time.time(),
                body_bytes=len(body),
                model=model if isinstance(model, str) else None,
                outcome="started",
            )
            self.records.append(record)
        remaining = self.remaining_seconds()
        if remaining <= 0:
            record.outcome = "deadline"
            self.stopped_reason = "trial_deadline"
            raise TrialStop("trial deadline reached")
        kwargs["timeout"] = min(float(kwargs.get("timeout") or remaining), remaining)
        try:
            response = self.transport(request, *args, **kwargs)
        except BaseException:
            record.outcome = "error"
            raise
        record.outcome = "ok"
        return response

    def halt(self, reason: str) -> None:
        with self._lock:
            if self.stopped_reason is None:
                self.stopped_reason = reason

    def summary(self) -> dict[str, Any]:
        return {
            "limit": self.limit,
            "physical_requests": len(self.records),
            "stopped_reason": self.stopped_reason,
            "elapsed_seconds": round(time.monotonic() - self.started_at, 3),
            "seconds_limit": self.seconds,
            "max_request_bytes": self.max_request_bytes,
            "records": [
                {
                    "index": record.index,
                    "body_bytes": record.body_bytes,
                    "model": record.model,
                    "outcome": record.outcome,
                }
                for record in self.records
            ],
        }


# ---------------------------------------------------------------------------
# Providers for the two modes.


class FakeTrialProvider:
    configured = True
    key = "fake-yandex"
    model = "fake-qwen-structural"

    def __init__(self, responses: dict[str, dict[str, Any]], *, case_ids: list[str]) -> None:
        self._responses = responses
        self._case_ids = list(case_ids)
        self.calls: list[dict[str, Any]] = []

    def complete(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        case_id = self._case_ids[min(len(self.calls), len(self._case_ids) - 1)]
        self.calls.append({
            "case_id": case_id,
            "messages_bytes": len(json.dumps(messages, ensure_ascii=False).encode("utf-8")),
            "serialized": messages,
        })
        return json.dumps(self._responses[case_id], ensure_ascii=False)


# ---------------------------------------------------------------------------
# Preflight: separate key, model, time, and an externally verifiable money limit.


def _float(value: str | None) -> float | None:
    try:
        return float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None


def build_preflight(
    *,
    max_request_bytes: int = QWEN_REQUEST_MAX_BYTES,
    environ: dict[str, str] | None = None,
    allow_real_provider: bool = False,
) -> dict[str, Any]:
    env = dict(os.environ if environ is None else environ)
    blockers: list[str] = []
    api_key = env.get("AVERON_QWEN_TRIAL_API_KEY", "").strip()
    model = env.get("AVERON_QWEN_TRIAL_MODEL", "").strip()
    base_url = env.get("AVERON_QWEN_TRIAL_BASE_URL", "https://ai.api.cloud.yandex.net/v1").strip()
    seconds_raw = env.get("AVERON_QWEN_TRIAL_SECONDS", str(DEFAULT_TRIAL_SECONDS)).strip()
    try:
        seconds = float(seconds_raw)
    except ValueError:
        seconds = 0.0
        blockers.append("invalid_trial_seconds")
    if not allow_real_provider:
        blockers.append("explicit_allow_real_provider_flag_missing")
    if env.get("AVERON_QWEN_TRIAL_CONFIRM", "").strip() != CONFIRMATION_TOKEN:
        blockers.append("owner_confirmation_token_missing")
    if not api_key:
        blockers.append("separate_trial_api_key_missing")
    if not model:
        blockers.append("trial_model_missing")
    if not base_url.startswith("https://"):
        blockers.append("trial_base_url_must_be_https")
    if not 60 <= seconds <= MAX_TRIAL_SECONDS:
        blockers.append("trial_seconds_outside_60_1800")

    prices = {name: _float(env.get(name)) for name in PRICE_LIMIT_KEYS}
    limit = prices[PRICE_LIMIT_KEYS[0]]
    spent = prices[PRICE_LIMIT_KEYS[1]]
    price_in = prices[PRICE_LIMIT_KEYS[2]]
    price_out = prices[PRICE_LIMIT_KEYS[3]]
    for name, value in prices.items():
        if value is None or value < 0:
            blockers.append(f"missing_or_invalid_{name.lower()}")
    remaining = None
    worst_case = None
    if None not in (limit, spent, price_in, price_out):
        remaining = round(float(limit) - float(spent), 6)
        # Tokens never outnumber UTF-8 bytes for byte-level BPE, so bytes are a
        # conservative upper bound for the input side.
        worst_case = round(
            MAX_PHYSICAL_REQUESTS * (
                (max_request_bytes / 1000.0) * float(price_in)
                + (QWEN_MAX_OUTPUT_TOKENS / 1000.0) * float(price_out)
            ),
            6,
        )
        if remaining <= 0:
            blockers.append("external_money_limit_already_exhausted")
        elif worst_case > remaining:
            blockers.append("worst_case_cost_exceeds_external_remaining_limit")
    return {
        "ok": not blockers,
        "blockers": blockers,
        "api_key_present": bool(api_key),
        "model": model or None,
        "base_url": base_url,
        "seconds": seconds,
        "max_physical_requests": MAX_PHYSICAL_REQUESTS,
        "max_input_bytes": max_request_bytes,
        "max_output_tokens": QWEN_MAX_OUTPUT_TOKENS,
        "single_process_required": True,
        "external_limit_rub": limit,
        "external_spent_rub": spent,
        "remaining_rub": remaining,
        "worst_case_cost_rub": worst_case,
        "money_check": (
            "Provide the key spend cap and current spend from the provider console; "
            "the trial refuses to start unless remaining >= worst_case_cost. "
            "After the run compare the console spend/usage with the trial report."
        ),
    }


def _provider_settings(preflight: dict[str, Any]) -> ProviderSettings:
    return ProviderSettings(
        key="yandex",
        label="Yandex Cloud AI Studio (P4.6 trial)",
        base_url=str(preflight["base_url"]).rstrip("/"),
        model=str(preflight["model"]),
        api_key=os.environ["AVERON_QWEN_TRIAL_API_KEY"].strip(),
        # Both documented schemes are preserved; every physical attempt counts.
        auth_schemes=("Bearer", "Api-Key"),
    )


# ---------------------------------------------------------------------------
# Runner.


async def _run_case(service: OneCHistoryImportService, case_id: str) -> dict[str, Any]:
    expected = EXPECTED[case_id]
    source = document_bytes(case_id)
    preview = await service.create_preview(
        UploadFile(filename=expected["file"], file=io.BytesIO(source)),
        owner_key=OWNER_KEY,
    )
    pending = service._pending[preview["preview_id"]]
    before_snapshot = service.repository.active_metadata()
    result: dict[str, Any] = {
        "case_id": case_id,
        "preview": {
            "structure_plan_required": preview["structure_plan_required"],
            "mapping_required": preview["mapping_required"],
            "layout_type": preview["layout_type"],
            "header_row": preview["header_row"],
            "sheet_name": preview["sheet_name"],
        },
        "analysis_status": None,
        "confirmed": None,
        "imported": None,
        "proposal": None,
        "validator_reasons": [],
        "events": [],
        "ledger_roles": {},
        "lookup": None,
        "snapshot_events": [],
    }

    if case_id == "A_known_flat":
        # Parse first: a successful import consumes the pinned preview file.
        parsed = await asyncio.to_thread(
            _parse_known,
            pending.path,
            pending.file_sha256,
            preview,
        )
        imported = await service.import_confirmed(
            ImportMappingRequest(
                preview_id=preview["preview_id"],
                sheet_name=preview["sheet_name"],
                header_row=preview["header_row"],
                layout_type=preview["layout_type"],
                field_mapping=preview["field_mapping"],
                item_name_parse_strategy=preview["item_name_parse_strategy"],
            ),
            owner_key=OWNER_KEY, actor=ACTOR, can_import_history=True,
        )
        result["imported"] = imported["status"]
        result["events"] = parsed["events"]
        result["ledger_roles"] = parsed["ledger_roles"]
        result["lookup"] = _lookup(service, "Клапан М-500", "ART-KNOWN", "шт")
        result["snapshot_events"] = _snapshot_events(service)
        result["snapshot_changed"] = service.repository.active_metadata() != before_snapshot
        return result

    analysis = await service.analyze_structure_with_ai(
        preview["preview_id"], owner_key=OWNER_KEY, actor=ACTOR, can_import_history=True,
    )
    result["analysis_status"] = analysis.get("status")
    result["validator_reasons"] = list(analysis.get("reasons") or [])
    if analysis.get("status") != "candidate_verified_for_human_confirmation":
        result["snapshot_events"] = _snapshot_events(service)
        result["snapshot_changed"] = service.repository.active_metadata() != before_snapshot
        return result

    candidate = service._pending[preview["preview_id"]].structure_plan_candidate
    result["proposal"] = _normalize_proposal(candidate)
    confirmed = await service.confirm_structure_plan(
        preview["preview_id"],
        StructurePlanConfirmationRequest(
            source_sha256=analysis["source_sha256"],
            plan_sha256=analysis["plan_sha256"],
            confirmed=True,
        ),
        owner_key=OWNER_KEY, actor=ACTOR, can_import_history=True,
    )
    result["confirmed"] = {
        "status": confirmed["status"],
        "event_count": confirmed.get("event_count"),
        "snapshot_activation_allowed": confirmed.get("snapshot_activation_allowed"),
    }
    # Recheck before import: a successful import consumes the pinned preview file.
    detailed = await asyncio.to_thread(
        recheck_confirmed_interpretation_plan,
        pending.path,
        candidate,
        confirmed_source_sha256=analysis["source_sha256"],
        confirmed_plan_sha256=interpretation_plan_sha256(candidate),
    )
    imported = await service.import_confirmed(
        ImportMappingRequest.model_validate(confirmed["import_request"]),
        owner_key=OWNER_KEY, actor=ACTOR, can_import_history=True,
    )
    result["imported"] = imported["status"]

    result["events"] = [_normalize_event(event) for event in detailed.get("events", [])]
    result["ledger_roles"] = {
        str(row["source_row"]): row["role"] for row in detailed.get("row_ledger", [])
    }
    first = EXPECTED[case_id]["expected_events"][0]
    result["lookup"] = _lookup(service, first["item_name"], first["item_code"], first["raw_unit"])
    result["snapshot_events"] = _snapshot_events(service)
    result["snapshot_changed"] = service.repository.active_metadata() != before_snapshot
    return result


def _parse_known(path: Path, file_sha256: str, preview: dict[str, Any]) -> dict[str, Any]:
    from averon_import.services.one_c_history.xlsx_import import parse_workbook

    if preview["layout_type"] == "hierarchical_grouped":
        group_mapping = preview["group_field_mapping"]
        event_mapping = preview["event_field_mapping"]
    else:
        group_mapping = {key: None for key in preview["group_field_mapping"]}
        event_mapping = preview["field_mapping"]
    parsed = parse_workbook(
        path,
        filename="A_known_flat.xlsx",
        file_sha256=file_sha256,
        sheet_name=preview["sheet_name"],
        header_row=preview["header_row"],
        headers=preview["headers"],
        layout_type=preview["layout_type"],
        field_mapping=event_mapping,
        item_name_parse_strategy=preview["item_name_parse_strategy"],
        group_header_row=preview.get("group_header_row"),
        event_header_row=preview.get("event_header_row"),
        group_headers=preview.get("group_headers"),
        group_field_mapping=group_mapping,
        event_field_mapping=event_mapping,
        group_header_signature=preview.get("group_header_signature"),
        event_header_signature=preview.get("event_header_signature"),
    )
    return {
        "events": [_normalize_parsed_event(event, event_mapping) for event in parsed.events],
        "ledger_roles": {str(row.source_row): row.role for row in parsed.row_ledger},
    }


def _normalize_parsed_event(event: Any, event_mapping: dict[str, int | None]) -> dict[str, Any]:
    cells = {}
    for field in (
        "quantity", "reported_unit_price_gross", "amount_gross", "document_date",
        "document_type", "document_reference", "counterparty", "currency",
    ):
        index = event_mapping.get(field)
        if index is not None:
            cells[field] = _cell_ref(index + 1, event.source_row)
    return {
        "source_row": event.source_row,
        "item_code": event.item_code,
        "item_name": event.item_name,
        "raw_unit": event.raw_unit,
        "quantity": event.quantity,
        "reported_unit_price": event.reported_unit_price_gross,
        "amount": event.amount_gross,
        "currency_code": event.source_facts.get("currency_code"),
        "group_source_row": None,
        "event_source_cells": cells,
    }


def _normalize_event(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_row": event.get("source_row"),
        "region_id": event.get("region_id"),
        "item_code": event.get("item_code"),
        "item_name": event.get("item_name"),
        "raw_unit": event.get("raw_unit"),
        "quantity": event.get("quantity"),
        "reported_unit_price": event.get("reported_unit_price"),
        "effective_unit_price": event.get("effective_unit_price"),
        "amount": event.get("amount"),
        "price_usable": event.get("price_usable"),
        "financial_price_usable": event.get("financial_price_usable"),
        "currency_code": event.get("currency_code"),
        "operation_kind": event.get("operation_kind"),
        "group_source_row": event.get("group_source_row"),
        "event_source_cells": event.get("event_source_cells", {}),
        "group_source_cells": event.get("group_source_cells", {}),
    }


def _normalize_proposal(candidate: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(candidate, dict):
        return None
    regions = []
    for region in candidate.get("regions", []):
        regions.append({
            "region_id": region["region_id"],
            "start_row": region["start_row"],
            "end_row": region["end_row"],
            "start_column": region["start_column"],
            "end_column": region["end_column"],
            "layout_type": region["layout_type"],
            "group_header_rows": list(region["group_header_rows"]),
            "event_header_rows": list(region["event_header_rows"]),
            "group_fields": {
                item["field"]: item["column_index"] for item in region["group_field_mappings"]
            },
            "event_fields": {
                item["field"]: item["column_index"] for item in region["event_field_mappings"]
            },
        })
    return {"sheet_name": candidate.get("sheet_name"), "regions": regions}


def _lookup(service: OneCHistoryImportService, name: str, code: str, unit: str) -> dict[str, Any]:
    intent = ProductIntent(
        source_row_id="p4-6-lookup", source_text=name, normalized_name=name,
        article=code, unit=unit, model="", required_attributes={}, search_queries=[],
    )
    lookup = OneCHistoryProvider(service.repository).lookup(intent)
    return {
        "outcome": lookup.outcome.value,
        "price": str(lookup.selected_offer.price) if lookup.selected_offer is not None else None,
    }


def _snapshot_events(service: OneCHistoryImportService) -> list[dict[str, Any]]:
    snapshot = service.repository.read_catalog_snapshot()
    if snapshot is None:
        return []
    result = []
    for item in snapshot.items:
        for event in item.events:
            result.append({
                "item_code": item.source_item_code,
                "item_name": item.display_name,
                "source_row": event.source_row,
                "quantity": str(event.quantity),
                "reported_unit_price": str(event.reported_unit_price_gross),
                "amount": str(event.amount_gross),
                "currency_code": event.currency_code,
            })
    result.sort(key=lambda entry: entry["source_row"])
    return result


def _compare(case_id: str, actual: dict[str, Any]) -> list[str]:
    expected = EXPECTED[case_id]
    failures: list[str] = []
    preview = actual["preview"]
    if preview["structure_plan_required"] != expected["structure_plan_required"]:
        failures.append("structure_plan_required mismatch")
    if preview["mapping_required"] != expected["mapping_required"]:
        failures.append("mapping_required mismatch")
    if case_id == "A_known_flat":
        if actual["imported"] != "succeeded":
            failures.append("deterministic import did not succeed")
        if not actual.get("snapshot_changed"):
            failures.append("deterministic import did not activate a snapshot")
    elif case_id == "C_ambiguous_summary":
        if actual["analysis_status"] != expected["expected_status"]:
            failures.append(f"status expected {expected['expected_status']}, got {actual['analysis_status']}")
        if actual.get("snapshot_changed"):
            failures.append("ambiguous document changed the active snapshot")
    else:
        if actual["analysis_status"] != "candidate_verified_for_human_confirmation":
            failures.append(f"analysis status {actual['analysis_status']}")
        if actual["confirmed"] is None or actual["confirmed"]["status"] != "structure_confirmed_for_import_review":
            failures.append("structure was not confirmed")
        if actual["imported"] != "succeeded":
            failures.append("structured import did not succeed")
        if not actual.get("snapshot_changed"):
            failures.append("structured import did not activate a snapshot")
        if actual["proposal"] is None or actual["proposal"]["regions"] != expected["regions"]:
            failures.append("proposed region/mapping contract differs from the frozen expectation")
        elif actual["proposal"]["sheet_name"] != "TDSheet":
            failures.append("server did not restore the selected sheet name")

    if actual["events"] != expected["expected_events"]:
        failures.append("events or source lineage differ from the frozen expectation")
    if actual["ledger_roles"] != expected["ledger_roles"]:
        failures.append("row-ledger roles differ from the frozen expectation")
    if "lookup" in expected and actual["lookup"] != expected["lookup"]:
        failures.append(f"lookup expected {expected['lookup']}, got {actual['lookup']}")

    expected_snapshot = sorted([
        {
            "item_code": event["item_code"], "item_name": event["item_name"],
            "source_row": event["source_row"], "quantity": event["quantity"],
            "reported_unit_price": event["reported_unit_price"], "amount": event["amount"],
            "currency_code": event["currency_code"],
        }
        for event in expected["expected_events"]
    ], key=lambda entry: entry["source_row"])
    if case_id != "C_ambiguous_summary" and actual["snapshot_events"] != expected_snapshot:
        failures.append("activated snapshot differs from the frozen expectation")
    return failures


def _privacy_failures(provider: FakeTrialProvider) -> list[str]:
    banned = [
        "ART-1", "WASH-1", "Клапан серия А", "Шайба усиленная", "TDSheet",
        "grouped-a", "grouped-b", "KNOWN-1", "Клапан М-500", "2026-08-01",
    ]
    failures = []
    for call in provider.calls:
        serialized = json.dumps(call["serialized"], ensure_ascii=False)
        for token in banned:
            if token in serialized:
                failures.append(f"{call['case_id']}: provider request leaks {token!r}")
        for source in (document_bytes("A_known_flat"), document_bytes("B_grouped_reordered")):
            import hashlib

            if hashlib.sha256(source).hexdigest() in serialized:
                failures.append(f"{call['case_id']}: provider request leaks a document hash")
    return failures


async def _run_trial(
    *,
    provider_factory: Callable[[], Any],
    max_request_bytes: int,
    stop_requested: Callable[[], bool] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    with tempfile.TemporaryDirectory(prefix="averon-p46-trial-") as directory:
        root = Path(directory)
        service = OneCHistoryImportService(OneCHistoryRepository(root / "data"))
        service.temp_root = root / "temp"
        service.temp_root.mkdir(parents=True, exist_ok=True)
        service.structure_ai_enabled = True
        service.structure_ai_provider_factory = provider_factory

        results = {}
        failures: list[str] = []
        for case_id in CASE_IDS:
            if stop_requested is not None and stop_requested():
                failures.append("operator requested an immediate stop")
                break
            try:
                actual = await _run_case(service, case_id)
            except TrialStop as exc:
                failures.append(f"{case_id}: hard stop: {exc}")
                break
            except Exception as exc:  # noqa: BLE001 - report type only, never the text
                failures.append(f"{case_id}: {type(exc).__name__}")
                break
            actual["failures"] = _compare(case_id, actual)
            results[case_id] = actual
            failures.extend(f"{case_id}: {failure}" for failure in actual["failures"])
            if actual["failures"]:
                break
        report = {
            "trial_version": TRIAL_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "max_request_bytes": max_request_bytes,
            "cases": results,
            "failures": failures,
        }
        return report, failures


@dataclass
class TrialRun:
    report: dict[str, Any]
    failures: list[str]
    guard: dict[str, Any]
    provider_calls: int = 0
    serialized_requests: list[dict[str, Any]] = field(default_factory=list)


def run_dry_run(*, out_dir: Path | None = None) -> TrialRun:
    """Offline rehearsal with a fake provider and a network-blocking transport."""

    responses = {case_id: _fake_response(case_id, "") for case_id in CASE_IDS if case_id != "A_known_flat"}
    provider = FakeTrialProvider(responses, case_ids=["B_grouped_reordered", "C_ambiguous_summary"])
    guard = PhysicalRequestGuard(
        transport=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("network disabled")),
    )
    with guard:
        report, failures = asyncio.run(
            _run_trial(provider_factory=lambda: provider, max_request_bytes=QWEN_REQUEST_MAX_BYTES)
        )
    privacy = _privacy_failures(provider)
    failures.extend(privacy)
    report["fake_provider_calls"] = len(provider.calls)
    report["privacy_failures"] = privacy
    report["physical_guard"] = guard.summary()
    if len(provider.calls) != 2:
        failures.append(f"fake AI calls expected 2, got {len(provider.calls)}")
    if guard.records:
        failures.append("dry-run attempted a physical network call")
    report["failures"] = failures
    if out_dir is not None:
        _write_outputs(out_dir, report, provider)
    return TrialRun(
        report=report,
        failures=failures,
        guard=guard.summary(),
        provider_calls=len(provider.calls),
        serialized_requests=[call["serialized"] for call in provider.calls],
    )


def run_live(*, out_dir: Path, allow_real_provider: bool, stop_file: Path | None = None) -> TrialRun:
    """Run the real provider only when the full, verifiable envelope is present."""

    preflight = build_preflight(allow_real_provider=allow_real_provider)
    if not preflight["ok"]:
        report = {
            "trial_version": TRIAL_VERSION,
            "mode": "live",
            "blocked": True,
            "preflight": preflight,
            "failures": list(preflight["blockers"]),
        }
        _write_outputs(out_dir, report, None)
        return TrialRun(report=report, failures=report["failures"], guard={})

    out_dir.mkdir(parents=True, exist_ok=True)
    lock_path = out_dir / ".trial.lock"
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        report = {
            "trial_version": TRIAL_VERSION,
            "mode": "live",
            "blocked": True,
            "preflight": preflight,
            "failures": ["another_trial_lock_present"],
        }
        _write_outputs(out_dir, report, None)
        return TrialRun(report=report, failures=report["failures"], guard={})
    os.write(lock_fd, str(os.getpid()).encode("ascii"))
    os.close(lock_fd)

    settings = _provider_settings(preflight)
    guard = PhysicalRequestGuard(seconds=float(preflight["seconds"]), stop_file=stop_file)

    def factory() -> OpenAICompatibleProvider:
        return OpenAICompatibleProvider(
            settings=settings,
            timeout_seconds=min(QWEN_SOCKET_TIMEOUT_SECONDS, guard.remaining_seconds()),
            temperature=0.0,
            max_tokens=QWEN_MAX_OUTPUT_TOKENS,
            max_response_bytes=PLAN_MAX_BYTES,
        )

    provider = factory()
    try:
        with guard:
            report, failures = asyncio.run(
                _run_trial(
                    provider_factory=factory,
                    max_request_bytes=QWEN_REQUEST_MAX_BYTES,
                    stop_requested=(stop_file.exists if stop_file is not None else None),
                )
            )
    finally:
        lock_path.unlink(missing_ok=True)
    report["mode"] = "live"
    report["preflight"] = preflight
    report["physical_guard"] = guard.summary()
    report["provider_diagnostics"] = {
        "last_call": {
            key: value for key, value in provider.last_call_diagnostics.items()
            if key in {"http_status", "latency_ms", "body_bytes", "finish_reason", "usage", "error_category"}
        },
    }
    report["failures"] = failures
    report["quality"] = _quality_section(report)
    _write_outputs(out_dir, report, None)
    return TrialRun(report=report, failures=failures, guard=guard.summary())


def _quality_section(report: dict[str, Any]) -> dict[str, Any]:
    cases = report.get("cases", {})
    b = cases.get("B_grouped_reordered", {})
    c = cases.get("C_ambiguous_summary", {})
    return {
        "proposal_quality_is_separate_from_import_correctness": True,
        "B_proposal_matched_frozen_structure": (
            (b.get("proposal") or {}).get("regions") == EXPECTED["B_grouped_reordered"]["regions"]
        ),
        "B_deterministic_import_matched_frozen_events": not b.get("failures"),
        "C_proposal_safely_rejected": c.get("analysis_status") == "rejected",
        "C_snapshot_activation_allowed": bool(c.get("snapshot_events")),
        "validator_acceptance_does_not_prove_interpretation": True,
    }


def _write_outputs(out_dir: Path, report: dict[str, Any], provider: FakeTrialProvider | None) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for case_id in CASE_IDS:
        (out_dir / EXPECTED[case_id]["file"]).write_bytes(document_bytes(case_id))
    (out_dir / "expectations.json").write_text(
        json.dumps(expectations(), ensure_ascii=False, indent=1), encoding="utf-8",
    )
    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8",
    )
    if provider is not None:
        (out_dir / "fake_provider_requests.json").write_text(
            json.dumps(
                [{"case_id": call["case_id"], "messages": call["serialized"]} for call in provider.calls],
                ensure_ascii=False, indent=1,
            ),
            encoding="utf-8",
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="P4.6 controlled real-Qwen structural trial")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "dry-run"):
        command = sub.add_parser(name)
        command.add_argument("--out", type=Path, required=True)
    live = sub.add_parser("live")
    live.add_argument("--out", type=Path, required=True)
    live.add_argument("--allow-real-provider", action="store_true")
    live.add_argument("--stop-file", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.command == "prepare":
        args.out.mkdir(parents=True, exist_ok=True)
        for case_id in CASE_IDS:
            (args.out / EXPECTED[case_id]["file"]).write_bytes(document_bytes(case_id))
        (args.out / "expectations.json").write_text(
            json.dumps(expectations(), ensure_ascii=False, indent=1), encoding="utf-8",
        )
        print(json.dumps({"prepared": str(args.out), "documents": [EXPECTED[c]["file"] for c in CASE_IDS]}))
        return 0

    if args.command == "dry-run":
        run = run_dry_run(out_dir=args.out)
        print(json.dumps({
            "failures": run.failures,
            "fake_provider_calls": run.provider_calls,
            "physical_requests": run.guard.get("physical_requests"),
            "out": str(args.out),
        }, ensure_ascii=False))
        return 0 if not run.failures else 1

    try:
        run = run_live(
            out_dir=args.out,
            allow_real_provider=args.allow_real_provider,
            stop_file=args.stop_file,
        )
    except TrialStop as exc:
        print(json.dumps({"blocked": True, "reason": str(exc)}))
        return 2
    print(json.dumps({"failures": run.failures, "guard": run.guard}, ensure_ascii=False))
    return 0 if not run.failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
