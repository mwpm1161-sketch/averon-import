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
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import io
import json
import math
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
# Reject absurd magnitudes before decimal quantisation can overflow. One
# trillion rubles is already far beyond any legitimate trial budget.
MAX_SUPPORTED_MONEY = Decimal("1000000000000")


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


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects inside the paid-trial boundary."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def build_trial_opener() -> urllib.request.OpenerDirector:
    """Opener with no redirect handler: only the inspected request is sent."""
    return urllib.request.build_opener(_NoRedirectHandler())


@dataclass
class RequestRecord:
    index: int
    started_at: float
    body_bytes: int
    model: str | None
    outcome: str


class PhysicalRequestGuard:
    """Wrap the HTTP transport with a hard count, deadline, endpoint and size cap."""

    def __init__(
        self,
        *,
        limit: int = MAX_PHYSICAL_REQUESTS,
        seconds: float = DEFAULT_TRIAL_SECONDS,
        max_request_bytes: int = QWEN_REQUEST_MAX_BYTES,
        transport: Callable[..., Any] | None = None,
        stop_file: Path | None = None,
        allowed_url: str | None = None,
        allowed_model: str | None = None,
        max_output_tokens: int | None = None,
    ) -> None:
        self.limit = int(limit)
        self.seconds = float(seconds)
        self.max_request_bytes = int(max_request_bytes)
        # The default transport deliberately follows no redirects.
        self.transport = transport or build_trial_opener().open
        self.stop_file = stop_file
        self.allowed_url = allowed_url
        self.allowed_model = allowed_model
        self.max_output_tokens = max_output_tokens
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
            if self.allowed_url is not None and str(getattr(request, "full_url", "")) != self.allowed_url:
                self.stopped_reason = "endpoint_mismatch"
                raise TrialStop("request endpoint differs from the approved endpoint")
            model = None
            max_tokens = None
            try:
                payload = json.loads(body.decode("utf-8"))
                model = payload.get("model")
                max_tokens = payload.get("max_tokens")
            except Exception:
                model = None
                max_tokens = None
            if self.allowed_model is not None and model != self.allowed_model:
                self.stopped_reason = "model_mismatch"
                raise TrialStop("request model differs from the approved model")
            if self.max_output_tokens is not None:
                if type(max_tokens) is not int or max_tokens > self.max_output_tokens:
                    self.stopped_reason = "output_token_cap_exceeded"
                    raise TrialStop("request exceeds the approved output-token cap")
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
            "allowed_url": self.allowed_url,
            "allowed_model": self.allowed_model,
            "max_output_tokens": self.max_output_tokens,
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


def _money(value: str | None) -> Decimal | None:
    """Parse a money/tariff value, rejecting anything non-finite or empty."""
    if value is None:
        return None
    text = str(value).strip().replace(",", ".")
    if not text:
        return None
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return number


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
    except (TypeError, ValueError):
        seconds = 0.0
    if not math.isfinite(seconds) or seconds <= 0:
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
    if not isinstance(max_request_bytes, int) or max_request_bytes <= 0:
        blockers.append("invalid_max_request_bytes")

    price_in = _money(env.get(PRICE_LIMIT_KEYS[2]))
    price_out = _money(env.get(PRICE_LIMIT_KEYS[3]))
    external_limit = _money(env.get(PRICE_LIMIT_KEYS[0]))
    external_spent = _money(env.get(PRICE_LIMIT_KEYS[1]))
    owner_budget = _money(env.get("AVERON_QWEN_TRIAL_OWNER_BUDGET_RUB"))
    owner_confirm = env.get("AVERON_QWEN_TRIAL_OWNER_BUDGET_CONFIRM", "").strip()
    external_cap_present = any(
        str(env.get(name, "")).strip() for name in PRICE_LIMIT_KEYS[:2]
    )

    prices_ok = True
    for name, value in ((PRICE_LIMIT_KEYS[2], price_in), (PRICE_LIMIT_KEYS[3], price_out)):
        if value is None or not value.is_finite():
            blockers.append(f"invalid_or_missing_{name.lower()}")
            prices_ok = False
        elif value > MAX_SUPPORTED_MONEY:
            blockers.append(f"money_value_outside_supported_range_{name.lower()}")
            prices_ok = False
        elif value <= 0:
            blockers.append(f"invalid_tariff_{name.lower()}")
            prices_ok = False

    external_supported = True
    if external_cap_present:
        for name, value in (
            (PRICE_LIMIT_KEYS[0], external_limit),
            (PRICE_LIMIT_KEYS[1], external_spent),
        ):
            if value is None or not value.is_finite():
                blockers.append(f"invalid_or_missing_{name.lower()}")
                external_supported = False
            elif value > MAX_SUPPORTED_MONEY or value < -MAX_SUPPORTED_MONEY:
                blockers.append(f"money_value_outside_supported_range_{name.lower()}")
                external_supported = False
        if external_limit is not None and external_limit <= 0:
            blockers.append("invalid_external_key_limit")
            external_supported = False
        if external_spent is not None and external_spent < 0:
            blockers.append("invalid_external_spent")
            external_supported = False

    owner_authorized = False
    remaining_base: Decimal | None = None
    if external_cap_present and external_supported:
        remaining_base = external_limit - external_spent
        external_limit_role = "owner_attested_soft_limit_not_enforced_by_the_app"
    elif not external_cap_present and owner_budget is not None:
        if owner_confirm != OWNER_BUDGET_CONFIRMATION_TOKEN:
            blockers.append("owner_authorized_budget_confirmation_missing")
        elif not owner_budget.is_finite() or owner_budget <= 0:
            blockers.append("invalid_owner_authorized_budget")
        elif owner_budget > MAX_SUPPORTED_MONEY:
            blockers.append("owner_authorized_budget_outside_supported_range")
        else:
            owner_authorized = True
            remaining_base = owner_budget
        external_limit_role = "owner_authorized_budget_without_provider_cap"
    else:
        external_limit_role = "owner_attested_soft_limit_not_enforced_by_the_app"
        if not external_cap_present:
            blockers.append("missing_external_money_envelope")
            external_supported = False

    remaining = None
    worst_case = None
    remaining_exact = None
    worst_case_exact = None
    if prices_ok and remaining_base is not None:
        try:
            quantum = Decimal("0.000001")
            remaining_exact = remaining_base.quantize(quantum, rounding=ROUND_FLOOR)
            # Tokens never outnumber UTF-8 bytes for byte-level BPE, so bytes are
            # a conservative upper bound for the input side. Round the budget up.
            worst_case_exact = (
                Decimal(MAX_PHYSICAL_REQUESTS) * (
                    (Decimal(max_request_bytes) / Decimal(1000)) * price_in
                    + (Decimal(QWEN_MAX_OUTPUT_TOKENS) / Decimal(1000)) * price_out
                )
            ).quantize(quantum, rounding=ROUND_CEILING)
        except (InvalidOperation, OverflowError, ValueError):
            blockers.append("invalid_money_arithmetic")
            remaining_exact = None
            worst_case_exact = None
        if remaining_exact is not None and worst_case_exact is not None:
            remaining = float(remaining_exact)
            worst_case = float(worst_case_exact)
            if not math.isfinite(remaining) or not math.isfinite(worst_case):
                blockers.append("non_finite_money_envelope")
            elif remaining <= 0:
                blockers.append("external_money_limit_already_exhausted")
            elif worst_case_exact > remaining_exact:
                blockers.append("worst_case_cost_exceeds_external_remaining_limit")
    money_check = (
        "The provider console spend cap is an owner-attested external limit; this app "
        "cannot enforce or read it. Provide the key cap and current spend from the console. "
        "The trial refuses to start unless the conservatively rounded worst-case cost fits "
        "inside the remaining amount. After the run compare the console spend/usage with "
        "the trial report. If the provider cap is only a notification, treat it as such."
        if not owner_authorized else
        "The owner explicitly authorized this single trial with a dedicated budget and no "
        "provider hard cap. The app does not enforce or verify a provider limit; the "
        "conservative worst-case cost must fit the authorized budget, and after the run "
        "the actual usage/cost must be checked separately."
    )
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
        "external_limit_rub": None if external_limit is None else float(external_limit),
        "external_spent_rub": None if external_spent is None else float(external_spent),
        "owner_authorized_budget": owner_authorized,
        "owner_budget_rub": None if owner_budget is None else float(owner_budget),
        "remaining_rub": remaining,
        "worst_case_cost_rub": worst_case,
        "remaining_rub_exact": None if remaining_exact is None else str(remaining_exact),
        "worst_case_cost_rub_exact": None if worst_case_exact is None else str(worst_case_exact),
        "app_enforces_money_limit": False,
        "external_limit_role": external_limit_role,
        "money_check": money_check,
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


TRANSPORT_STATUSES = frozenset({"timeout", "unavailable"})
CANDIDATE_STATUS = "candidate_verified_for_human_confirmation"


async def _run_case(
    service: OneCHistoryImportService,
    case_id: str,
    factory_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if factory_context is not None:
        factory_context["case_id"] = case_id
    expected = EXPECTED[case_id]
    source = document_bytes(case_id)
    preview = await service.create_preview(
        UploadFile(filename=expected["file"], file=io.BytesIO(source)),
        owner_key=OWNER_KEY,
    )
    pending = service._pending[preview["preview_id"]]
    before_snapshot = service.repository.active_metadata()
    before_version = service.repository.catalog_version()
    result: dict[str, Any] = {
        "case_id": case_id,
        "outcome": "pending",
        "error_kind": None,
        "preview": {
            "structure_plan_required": preview["structure_plan_required"],
            "mapping_required": preview["mapping_required"],
            "layout_type": preview["layout_type"],
            "header_row": preview["header_row"],
            "sheet_name": preview["sheet_name"],
        },
        "analysis_status": None,
        "analysis_reason": None,
        "validator_reasons": [],
        "proposal": None,
        "proposal_matched": None,
        "region_ids_canonicalized": None,
        "deterministic_matched": None,
        "confirmation_kind": None,
        "confirmed": None,
        "imported": None,
        "import_kind": None,
        "events": [],
        "ledger_roles": {},
        "lookup": None,
        "snapshot_events": [],
        "snapshot_unchanged": True,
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
        result["import_kind"] = "deterministic"
        result["events"] = parsed["events"]
        result["ledger_roles"] = parsed["ledger_roles"]
        result["lookup"] = _lookup(service, "Клапан М-500", "ART-KNOWN", "шт")
        result["snapshot_events"] = _snapshot_events(service)
        result["snapshot_unchanged"] = (
            service.repository.active_metadata() == before_snapshot
            and service.repository.catalog_version() == before_version
        )
        result["outcome"] = "pending"
        return result

    analysis = await service.analyze_structure_with_ai(
        preview["preview_id"], owner_key=OWNER_KEY, actor=ACTOR, can_import_history=True,
    )
    status = analysis.get("status")
    result["analysis_status"] = status
    result["analysis_reason"] = analysis.get("reason")
    result["validator_reasons"] = list(analysis.get("reasons") or [])
    result["snapshot_unchanged"] = (
        service.repository.active_metadata() == before_snapshot
        and service.repository.catalog_version() == before_version
    )

    if case_id == "C_ambiguous_summary":
        # This document must never reach confirmation or import. Only a refusal
        # by the model or by the validator is a safe outcome; an accepted
        # candidate, a transport error or a budget stop is a trial failure.
        if status == "rejected":
            reason = str(analysis.get("reason") or "")
            if reason.startswith("ai_response"):
                # An unusable answer does not prove that the model understood
                # the ambiguous document, so it is inconclusive, not a pass.
                result["rejection_kind"] = "model_response_unusable"
                result["outcome"] = "blocked"
                result["error_kind"] = "model_response_unusable"
            else:
                result["rejection_kind"] = "validator_rejected"
                result["outcome"] = "passed"
        elif status == CANDIDATE_STATUS:
            result["outcome"] = "failed"
            result["error_kind"] = "unexpected_acceptance"
        elif status in TRANSPORT_STATUSES:
            result["outcome"] = "blocked"
            result["error_kind"] = "transport_error"
        else:
            result["outcome"] = "blocked"
            result["error_kind"] = f"analysis_{status or 'unknown'}"
        result["snapshot_events"] = _snapshot_events(service)
        return result

    # B: validate the model proposal before any confirmation or import.
    if status != CANDIDATE_STATUS:
        result["error_kind"] = (
            "transport_error" if status in TRANSPORT_STATUSES else "model_did_not_propose_useable_plan"
        )
        result["outcome"] = "blocked" if status in TRANSPORT_STATUSES else "failed"
        result["snapshot_events"] = _snapshot_events(service)
        return result

    candidate = service._pending[preview["preview_id"]].structure_plan_candidate
    result["proposal"] = _normalize_proposal(candidate)
    canonical = _canonicalize_proposal(result["proposal"], expected["regions"])
    proposal_matched = (
        canonical is not None
        and canonical["regions"] == expected["regions"]
    )
    result["proposal_matched"] = proposal_matched
    result["region_ids_canonicalized"] = (
        canonical is not None
        and canonical["regions"] != result["proposal"]["regions"]
    )
    if not proposal_matched:
        result["outcome"] = "failed"
        result["error_kind"] = "proposal_mismatch"
        return result

    detailed = await asyncio.to_thread(
        recheck_confirmed_interpretation_plan,
        pending.path,
        candidate,
        confirmed_source_sha256=analysis["source_sha256"],
        confirmed_plan_sha256=interpretation_plan_sha256(candidate),
    )
    if detailed.get("status") != "verified_for_human_review":
        result["outcome"] = "failed"
        result["error_kind"] = "deterministic_plan_rejected"
        result["deterministic_reasons"] = list(detailed.get("reasons") or [])[:5]
        return result

    result["events"] = [_normalize_event(event) for event in detailed.get("events", [])]
    result["ledger_roles"] = {
        str(row["source_row"]): row["role"] for row in detailed.get("row_ledger", [])
    }
    # Region ids are arbitrary model labels; compare events by their matching
    # region geometry while preserving group membership and lineage.
    event_region_mapping = _region_id_mapping(candidate.get("regions", []), expected["regions"]) or {}
    canonical_events = [
        {
            **event,
            "region_id": event_region_mapping.get(event.get("region_id"), event.get("region_id")),
        }
        for event in result["events"]
    ]
    deterministic_matched = (
        canonical_events == expected["expected_events"]
        and result["ledger_roles"] == expected["ledger_roles"]
    )
    result["deterministic_matched"] = deterministic_matched
    if not deterministic_matched:
        result["outcome"] = "failed"
        result["error_kind"] = "deterministic_mismatch"
        return result

    # Automated test confirmation, explicitly distinct from the browser flow.
    confirmed = await service.confirm_structure_plan(
        preview["preview_id"],
        StructurePlanConfirmationRequest(
            source_sha256=analysis["source_sha256"],
            plan_sha256=analysis["plan_sha256"],
            confirmed=True,
        ),
        owner_key=OWNER_KEY, actor=ACTOR, can_import_history=True,
    )
    result["confirmation_kind"] = "automated_test"
    result["confirmed"] = {
        "status": confirmed["status"],
        "kind": "automated_test",
        "event_count": confirmed.get("event_count"),
        "snapshot_activation_allowed": confirmed.get("snapshot_activation_allowed"),
    }
    if confirmed.get("status") != "structure_confirmed_for_import_review":
        result["outcome"] = "failed"
        result["error_kind"] = "confirmation_failed"
        return result

    imported = await service.import_confirmed(
        ImportMappingRequest.model_validate(confirmed["import_request"]),
        owner_key=OWNER_KEY, actor=ACTOR, can_import_history=True,
    )
    result["imported"] = imported["status"]
    result["import_kind"] = "automated_test"
    first = expected["expected_events"][0]
    result["lookup"] = _lookup(service, first["item_name"], first["item_code"], first["raw_unit"])
    result["snapshot_events"] = _snapshot_events(service)
    result["snapshot_unchanged"] = (
        service.repository.active_metadata() == before_snapshot
        and service.repository.catalog_version() == before_version
    )
    result["outcome"] = "pending"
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


REGION_COORDINATE_KEYS = ("start_row", "end_row", "start_column", "end_column")


def _region_coordinate_key(region: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(region.get(key) for key in REGION_COORDINATE_KEYS)


def _region_id_mapping(
    actual_regions: list[dict[str, Any]],
    expected_regions: list[dict[str, Any]],
) -> dict[str, str] | None:
    """Map actual region ids to frozen ids using unambiguous coordinates.

    Region ids are arbitrary model labels; only the region geometry is semantic.
    The mapping fails when either side has duplicate ids/coordinates or when the
    correspondence is not one-to-one.
    """
    if not isinstance(actual_regions, list) or not isinstance(expected_regions, list):
        return None
    if len(actual_regions) != len(expected_regions) or not actual_regions:
        return None
    actual_ids = [region.get("region_id") for region in actual_regions]
    if any(not isinstance(region_id, str) for region_id in actual_ids):
        return None
    if len(set(actual_ids)) != len(actual_ids):
        return None
    expected_by_coordinates: dict[tuple[Any, ...], str] = {}
    for region in expected_regions:
        key = _region_coordinate_key(region)
        if key in expected_by_coordinates:
            return None
        expected_by_coordinates[key] = region["region_id"]
    mapping: dict[str, str] = {}
    used_expected: set[str] = set()
    for region in actual_regions:
        expected_id = expected_by_coordinates.get(_region_coordinate_key(region))
        if expected_id is None or expected_id in used_expected:
            return None
        used_expected.add(expected_id)
        mapping[region["region_id"]] = expected_id
    if len(used_expected) != len(expected_regions):
        return None
    return mapping


def _canonicalize_proposal(
    proposal: dict[str, Any] | None,
    expected_regions: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Trial-only comparison form; the model candidate and its hash stay untouched."""
    if not isinstance(proposal, dict) or not isinstance(proposal.get("regions"), list):
        return None
    mapping = _region_id_mapping(proposal["regions"], expected_regions)
    if mapping is None:
        return None
    regions = []
    for region in proposal["regions"]:
        canonical = dict(region)
        canonical["region_id"] = mapping[region["region_id"]]
        regions.append(canonical)
    return {"sheet_name": proposal.get("sheet_name"), "regions": regions}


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

    outcome = actual.get("outcome")
    if outcome == "blocked":
        failures.append(f"blocked: {actual.get('error_kind') or 'unknown'}")
    elif outcome == "failed":
        failures.append(f"failed: {actual.get('error_kind') or 'unknown'}")

    # A scenario that reached the evaluation stage is checked unconditionally,
    # even while its outcome is still "pending": pending must never hide wrong
    # events, ledger, lookup or snapshot results.
    completed = outcome in {"pending", "passed"}

    if case_id == "A_known_flat":
        if completed:
            if actual["imported"] != "succeeded":
                failures.append("deterministic import did not succeed")
            if actual.get("snapshot_unchanged") is not False:
                failures.append("deterministic import did not activate a snapshot")
    elif case_id == "C_ambiguous_summary":
        if completed:
            if actual["analysis_status"] != "rejected":
                failures.append("ambiguous document was not safely refused")
            if actual.get("confirmed") is not None or actual.get("imported") is not None:
                failures.append("ambiguous document was confirmed or imported")
            if actual.get("snapshot_unchanged") is not True:
                failures.append("ambiguous document changed the active snapshot")
    else:
        if completed:
            if (actual.get("confirmation_kind") != "automated_test"
                    or actual["confirmed"] is None
                    or actual["confirmed"]["status"] != "structure_confirmed_for_import_review"):
                failures.append("structure was not confirmed by the automated test step")
            if actual["imported"] != "succeeded":
                failures.append("structured import did not succeed")
            if actual.get("snapshot_unchanged") is not False:
                failures.append("structured import did not activate a snapshot")

    if completed:
        actual_events = actual["events"]
        if case_id == "B_grouped_reordered" and actual.get("proposal"):
            region_mapping = _region_id_mapping(
                actual["proposal"].get("regions", []), expected["regions"],
            )
            if region_mapping is not None:
                actual_events = [
                    {**event, "region_id": region_mapping.get(event.get("region_id"), event.get("region_id"))}
                    for event in actual_events
                ]
        if actual_events != expected["expected_events"]:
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
    factory_context: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    with tempfile.TemporaryDirectory(prefix="averon-p46-trial-") as directory:
        root = Path(directory)
        service = OneCHistoryImportService(OneCHistoryRepository(root / "data"))
        service.temp_root = root / "temp"
        service.temp_root.mkdir(parents=True, exist_ok=True)
        service.structure_ai_enabled = True
        service.structure_ai_provider_factory = provider_factory

        results: dict[str, Any] = {
            case_id: {
                "case_id": case_id,
                "outcome": "not_run",
                "failures": [],
            }
            for case_id in CASE_IDS
        }
        failures: list[str] = []
        for case_id in CASE_IDS:
            if stop_requested is not None and stop_requested():
                failures.append("operator requested an immediate stop")
                break
            try:
                actual = await _run_case(service, case_id, factory_context)
            except TrialStop as exc:
                results[case_id] = {
                    "case_id": case_id, "outcome": "blocked",
                    "error_kind": "budget_or_stop_guard", "failures": [f"hard stop: {exc}"],
                }
                failures.append(f"{case_id}: hard stop: {exc}")
                break
            except Exception as exc:  # noqa: BLE001 - report type only, never the text
                results[case_id] = {
                    "case_id": case_id, "outcome": "blocked",
                    "error_kind": f"exception_{type(exc).__name__}", "failures": [type(exc).__name__],
                }
                failures.append(f"{case_id}: {type(exc).__name__}")
                break
            actual["failures"] = _compare(case_id, actual)
            if actual["failures"]:
                # Any concrete error must override pending/passed. Blocked stays
                # blocked because the cause is inconclusive rather than wrong.
                if actual.get("outcome") != "blocked":
                    actual["outcome"] = "failed"
            elif actual.get("outcome") == "pending":
                actual["outcome"] = "passed"
            results[case_id] = actual
            failures.extend(f"{case_id}: {failure}" for failure in actual["failures"])
            if actual["outcome"] != "passed":
                break
        report = {
            "trial_version": TRIAL_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "max_request_bytes": max_request_bytes,
            "cases": results,
            "failures": failures,
            "global_failures": [],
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
    global_failures = list(privacy)
    if len(provider.calls) != 2:
        global_failures.append(f"fake AI calls expected 2, got {len(provider.calls)}")
    if guard.records:
        global_failures.append("dry-run attempted a physical network call")
    failures.extend(global_failures)
    report["fake_provider_calls"] = len(provider.calls)
    report["privacy_failures"] = privacy
    report["physical_guard"] = guard.summary()
    report["provider_diagnostics"] = [
        {"case_id": call["case_id"], "usage_available": False, "diagnostics": {}}
        for call in provider.calls
    ]
    report["failures"] = failures
    report["global_failures"] = global_failures
    report["quality"] = _quality_section(report)
    if out_dir is not None:
        _write_outputs(out_dir, report, provider)
    return TrialRun(
        report=report,
        failures=failures,
        guard=guard.summary(),
        provider_calls=len(provider.calls),
        serialized_requests=[call["serialized"] for call in provider.calls],
    )


TRIAL_STATE_DIRNAME = "averon-p4-6-qwen-trial-state"
REPEAT_CONFIRMATION_TOKEN = "I_ACCEPT_REPEAT_REAL_CHARGES"
OWNER_BUDGET_CONFIRMATION_TOKEN = "I_ACCEPT_OWNER_AUTHORIZED_BUDGET"


def trial_state_dir() -> Path:
    return Path(tempfile.gettempdir()) / TRIAL_STATE_DIRNAME


def _acquire_machine_lock(state_dir: Path) -> Path:
    """One live trial per machine, regardless of the --out directory."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "live.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
    finally:
        os.close(fd)
    return lock_path


def _completed_marker(state_dir: Path) -> Path:
    return state_dir / "completed.json"


def _has_completed_trial(state_dir: Path) -> bool:
    return _completed_marker(state_dir).is_file()


def _mark_started(state_dir: Path) -> None:
    """Persist the intent to spend before the first paid connection."""
    state_dir.mkdir(parents=True, exist_ok=True)
    _completed_marker(state_dir).write_text(
        json.dumps({
            "started_at": datetime.now(timezone.utc).isoformat(),
            "status": "started",
            "physical_requests": None,
        }, ensure_ascii=False),
        encoding="utf-8",
    )


def _mark_completed(state_dir: Path, report: dict[str, Any], guard_summary: dict[str, Any]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    _completed_marker(state_dir).write_text(
        json.dumps({
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "status": "completed",
            "physical_requests": guard_summary.get("physical_requests"),
            "stopped_reason": guard_summary.get("stopped_reason"),
            "overall_status": (report.get("quality") or {}).get("overall_status"),
        }, ensure_ascii=False),
        encoding="utf-8",
    )


def _collect_provider_diagnostics(instances: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    allowed = {"http_status", "latency_ms", "body_bytes", "finish_reason", "usage", "error_category"}
    for item in instances:
        diagnostics = dict(getattr(item["provider"], "last_call_diagnostics", {}) or {})
        filtered = {key: value for key, value in diagnostics.items() if key in allowed}
        result.append({
            "case_id": item.get("case_id"),
            "usage_available": isinstance(filtered.get("usage"), dict),
            "diagnostics": filtered,
        })
    return result


def run_live(
    *,
    out_dir: Path,
    allow_real_provider: bool,
    stop_file: Path | None = None,
    state_dir: Path | None = None,
) -> TrialRun:
    """Run the real provider only when the full, verifiable envelope is present.

    The machine lock covers the previous-trial check, the repeat confirmation,
    the run itself and the durable spend marker, so a crash cannot silently
    enable a second paid attempt.
    """

    preflight = build_preflight(allow_real_provider=allow_real_provider)
    state_dir = state_dir or trial_state_dir()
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
    try:
        lock_path = _acquire_machine_lock(state_dir)
    except FileExistsError:
        report = {
            "trial_version": TRIAL_VERSION,
            "mode": "live",
            "blocked": True,
            "preflight": preflight,
            "failures": ["another_live_trial_is_running"],
        }
        _write_outputs(out_dir, report, None)
        return TrialRun(report=report, failures=report["failures"], guard={})

    try:
        if _has_completed_trial(state_dir) and (
            os.environ.get("AVERON_QWEN_TRIAL_REPEAT_CONFIRM", "").strip() != REPEAT_CONFIRMATION_TOKEN
        ):
            report = {
                "trial_version": TRIAL_VERSION,
                "mode": "live",
                "blocked": True,
                "preflight": preflight,
                "failures": ["previous_paid_trial_requires_repeat_confirmation"],
            }
            _write_outputs(out_dir, report, None)
            return TrialRun(report=report, failures=report["failures"], guard={})

        # Persist the spend intent before any provider instance or request exists.
        _mark_started(state_dir)

        settings = _provider_settings(preflight)
        guard = PhysicalRequestGuard(
            seconds=float(preflight["seconds"]),
            stop_file=stop_file,
            allowed_url=f"{settings.base_url}/chat/completions",
            allowed_model=settings.model,
            max_output_tokens=QWEN_MAX_OUTPUT_TOKENS,
        )
        context: dict[str, Any] = {"case_id": None, "instances": []}

        def factory() -> OpenAICompatibleProvider:
            provider = OpenAICompatibleProvider(
                settings=settings,
                timeout_seconds=min(QWEN_SOCKET_TIMEOUT_SECONDS, guard.remaining_seconds()),
                temperature=0.0,
                max_tokens=QWEN_MAX_OUTPUT_TOKENS,
                max_response_bytes=PLAN_MAX_BYTES,
            )
            context["instances"].append({"case_id": context["case_id"], "provider": provider})
            return provider

        try:
            with guard:
                report, failures = asyncio.run(
                    _run_trial(
                        provider_factory=factory,
                        max_request_bytes=QWEN_REQUEST_MAX_BYTES,
                        stop_requested=(stop_file.exists if stop_file is not None else None),
                        factory_context=context,
                    )
                )
        except BaseException:
            # A crash after a physical request still consumed paid budget.
            _mark_completed(state_dir, {}, guard.summary())
            raise

        report["mode"] = "live"
        report["preflight"] = preflight
        report["physical_guard"] = guard.summary()
        report["provider_diagnostics"] = _collect_provider_diagnostics(context["instances"])
        report["failures"] = failures
        report.setdefault("global_failures", [])
        report["quality"] = _quality_section(report)
        _mark_completed(state_dir, report, guard.summary())
        _write_outputs(out_dir, report, None)
        return TrialRun(report=report, failures=failures, guard=guard.summary())
    finally:
        lock_path.unlink(missing_ok=True)




def _case_outcome(cases: dict[str, Any], case_id: str) -> str:
    case = cases.get(case_id) or {}
    outcome = case.get("outcome")
    return outcome if outcome in {"passed", "failed", "blocked", "not_run"} else "not_run"


def _overall_status(statuses: dict[str, str]) -> str:
    values = list(statuses.values())
    if all(value == "not_run" for value in values):
        return "not_run"
    if "failed" in values:
        return "failed"
    if "blocked" in values or "not_run" in values:
        return "blocked"
    return "passed"


def _quality_section(report: dict[str, Any]) -> dict[str, Any]:
    cases = report.get("cases", {})
    statuses = {case_id: _case_outcome(cases, case_id) for case_id in CASE_IDS}
    b = cases.get("B_grouped_reordered") or {}
    c = cases.get("C_ambiguous_summary") or {}
    b_status = statuses["B_grouped_reordered"]
    c_status = statuses["C_ambiguous_summary"]

    b_proposal = None if b_status in {"not_run", "blocked"} else (
        True if b_status == "passed" and b.get("proposal_matched") is True else False
    )
    b_deterministic = None if b_status in {"not_run", "blocked"} else (
        True if b_status == "passed" and b.get("deterministic_matched") is True else False
    )
    c_rejected = None if c_status in {"not_run", "blocked"} else (
        True if c_status == "passed" and c.get("analysis_status") == "rejected" else False
    )
    if c_status in {"not_run", "blocked"}:
        c_activation = None
    elif c_status == "passed":
        c_activation = False if c.get("snapshot_unchanged") is True else True
    else:
        c_activation = True
    overall = _overall_status(statuses)
    if report.get("global_failures") and overall != "failed":
        # Privacy failures, request-count errors and other global failures are
        # never masked by a green per-case outcome.
        overall = "failed"
    return {
        "overall_status": overall,
        "cases": statuses,
        "proposal_quality_is_separate_from_import_correctness": True,
        "B_proposal_matched_frozen_structure": b_proposal,
        "B_deterministic_import_matched_frozen_events": b_deterministic,
        "C_proposal_safely_rejected": c_rejected,
        "C_snapshot_activation_allowed": c_activation,
        "C_previous_snapshot_unchanged": (
            c.get("snapshot_unchanged") if c_status in {"passed", "failed"} else None
        ),
        "C_rejection_kind": c.get("rejection_kind"),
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
