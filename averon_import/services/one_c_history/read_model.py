"""Bounded, source-backed read models for historical 1C purchase evidence."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


class OneCHistoryReadError(RuntimeError):
    """Safe, path-free signal that the active history snapshot is unreadable."""


@dataclass(frozen=True, slots=True)
class OneCHistoryVariant:
    variant_id: str
    item_name: str
    raw_unit: str
    unit_family: str | None
    article: str
    manufacturer: str
    characteristic: str
    first_source_row: int
    provenance_valid: bool = True


@dataclass(frozen=True, slots=True)
class OneCHistoryEvent:
    event_id: str
    item_id: str
    document_date: str
    document_type: str
    counterparty: str
    quantity: Decimal | None
    reported_unit_price_gross: Decimal | None
    effective_unit_price_gross: Decimal | None
    amount_gross: Decimal | None
    price_usable: bool
    price_basis: str
    raw_unit: str
    unit_family: str | None
    currency: str
    source_row: int
    provenance_valid: bool = True
    numeric_values_valid: bool = True
    warehouse: str = ""
    operation_kind: str = ""
    operation_status: str = ""
    operation_basis: str = ""
    document_reference: str = ""
    currency_status: str = "uncertain"
    currency_code: str = ""
    currency_basis: str = ""
    currency_default_applied: bool = False
    currency_source_value: str | None = None
    group_currency_source_value: str | None = None
    currency_evidence: tuple[tuple[str, str, str], ...] = ()
    tax_basis_status: str = "unknown"
    tax_basis: str = "unknown"
    tax_basis_basis: str = ""
    reported_unit_price_header: str | None = None
    amount_header: str | None = None
    vat_rate_source_value: str | None = None
    vat_rate_header: str | None = None
    tax_basis_evidence: tuple[tuple[str, str | None], ...] = ()
    document_stable_reference: str = ""
    document_line_number: str = ""
    document_identity_status: str = "legacy_unverified"
    document_identity_basis: str = ""
    document_identity_key_sha256: str = ""
    document_identity_conflict_fields: tuple[str, ...] = ()
    document_identity_related_source_rows: tuple[int, ...] = ()
    document_identity_related_source_count: int = 0


@dataclass(frozen=True, slots=True)
class OneCHistoryItem:
    item_id: str
    source_item_code: str
    display_name: str
    raw_unit: str
    unit_family: str | None
    identity_quality: str
    group_number: int | None
    article: str
    manufacturer: str
    characteristic: str
    variants: tuple[OneCHistoryVariant, ...]
    events: tuple[OneCHistoryEvent, ...]
    provenance_valid: bool = True
    integrity_conflicts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OneCHistoryCatalogSnapshot:
    version: str
    items: tuple[OneCHistoryItem, ...]
