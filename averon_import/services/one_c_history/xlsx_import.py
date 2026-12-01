from __future__ import annotations

from collections import Counter
import copy
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Context, Decimal, DecimalException, InvalidOperation, ROUND_HALF_EVEN, localcontext
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import tempfile
import unicodedata
import zipfile
from xml.etree import ElementTree

from openpyxl import load_workbook
from openpyxl.utils.cell import range_boundaries

from averon_import.core.unit_normalization import normalize_unit_family
from averon_import.services.one_c_history.models import FIELD_NAMES


OPERATION_CLASSIFICATION_PARSER_VERSION = 10
CURRENCY_CLASSIFICATION_PARSER_VERSION = 11
TAX_BASIS_CLASSIFICATION_PARSER_VERSION = 12
DOCUMENT_IDENTITY_CLASSIFICATION_PARSER_VERSION = 13
PARSER_VERSION = DOCUMENT_IDENTITY_CLASSIFICATION_PARSER_VERSION
SUPPORTED_PROFILE_PARSER_VERSIONS = frozenset(range(1, PARSER_VERSION + 1))
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_ZIP_MEMBERS = 1500
MAX_UNCOMPRESSED_BYTES = 120 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100
MAX_ROWS = 75_000
MAX_COLUMNS = 100
ROW_LEDGER_VERSION = 1
ROW_EVIDENCE_FORMAT = "xlsx-openpyxl-cells-sha256-v1"
MAX_HEADER_SCAN_ROWS = 50
MAX_MERGED_RANGES_FOR_EVIDENCE = 4096
TOO_MANY_ROWS_MESSAGE = "Отчёт содержит слишком много строк. Поддерживается не более 75 000 строк данных"
MAX_HEADER_LENGTH = 512
MAX_PREVIEW_ROWS = 12
MAX_WARNING_EXAMPLES = 5
EFFECTIVE_UNIT_PRICE_PRECISION = 50
_MAX_DECIMAL_DIGITS = 30
_MIN_DECIMAL_EXPONENT = -18
_MAX_DECIMAL_ADJUSTED = 30
_MAX_NUMERIC_LEXEME_LENGTH = 128
_CURRENCY_SUFFIX_RE = re.compile(r"\s*(?:₽|руб(?:\.|ля|лей)?|rub)$", re.IGNORECASE)
_CURRENCY_VALUE_MAX_LENGTH = 128
_SUPPORTED_CURRENCY_CODES = frozenset({
    "AED", "AMD", "AUD", "AZN", "BYN", "CAD", "CHF", "CNY", "CZK", "DKK", "EUR", "GBP",
    "GEL", "HKD", "HUF", "IDR", "ILS", "INR", "IRR", "ISK", "JPY", "KGS", "KRW", "KWD",
    "KZT", "MXN", "MYR", "NGN", "NOK", "NZD", "OMR", "PLN", "QAR", "RON", "RUB", "SAR",
    "SEK", "SGD", "THB", "TJS", "TMT", "TRY", "TWD", "UAH", "USD", "UZS", "VND", "ZAR",
})
_CURRENCY_ALIASES = {
    "₽": "RUB", "руб": "RUB", "руб.": "RUB", "рубль": "RUB", "рубля": "RUB",
    "рублей": "RUB", "российский рубль": "RUB", "рубль российский": "RUB",
    "евро": "EUR", "доллар сша": "USD", "доллары сша": "USD", "us dollar": "USD",
}
_NESTED_GROUP_LABEL_RE = re.compile(
    r"^\s*(раздел|секция|подраздел|подгруппа|номенклатура)\s*:\s*(\S.*?)\s*$",
    re.IGNORECASE,
)
_NUMERIC_QUALIFIER_RE = re.compile(
    r"(?i)\b(?:не\s+более|не\s+менее|до|около|примерно|более|менее|"
    r"цена|стоимость|сумма|итого|price|cost|amount|total|up\s+to|no\s+more\s+than)\b|"
    r"₽|руб(?:\.|ля|лей)?"
)
MAX_EXCEL_ROWS = 1_048_576
MAX_EXCEL_COLUMNS = 16_384
_OFFICE_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

FIELD_ALIASES = {
    "item_code": {"кодноменклатуры", "номенклатурныйкод", "номерноменклатуры", "номеркодноменклатуры", "номенклатурныйномер", "itemcode", "nomenclaturenumber", "1citemcode"},
    "item_name": {"номенклатураедизм", "номенклатура", "наименование", "товар", "номенклатуранаименование", "itemname", "item"},
    "unit": {"едизм", "единицаизмерения", "единица", "unit", "measurementunit"},
    "quantity": {"колво", "количество", "количествоединиц", "qty", "quantity"},
    "reported_unit_price_gross": {"ценасндс", "ценасучетомндс", "ценабрутто", "ценабезндс", "ценабезучетандс", "ценанетто", "цена", "unitpricegross", "grossunitprice", "reportedunitpricegross", "unitpricenet", "netunitprice"},
    "amount_gross": {"суммасндс", "суммаучетомндс", "суммабрутто", "суммабезндс", "суммабезучетандс", "сумманетто", "сумма", "amountgross", "grossamount", "amountnet", "netamount"},
    "document_date": {"датадокумента", "датапоступления", "дата", "documentdate", "date"},
    "document_type": {"типдокумента", "виддокумента", "типоперации", "documenttype"},
    "document_reference": {"документприхода", "документ", "номердокумента", "основание", "documentreference", "document"},
    "counterparty": {"контрагент", "поставщик", "наименованиеконтрагента", "counterparty", "supplier"},
    "warehouse": {"склад"},
    "contract": {"договор", "контракт", "contract"},
    "article": {"артикул", "кодтовара", "article", "sku"},
    "manufacturer": {"производитель", "бренд", "manufacturer", "brand"},
    "characteristic": {"характеристика", "характеристиканоменклатуры", "characteristic"},
    "supplier_code": {"кодпоставщика", "suppliercode"},
    "supplier_inn": {"инн", "иннпоставщика", "supplierinn"},
    "vat_rate": {"ставкандс", "ндс", "vatrate"},
    "currency": {"валюта", "currency"},
    "organization": {"организация", "organization"},
    "document_stable_reference": {"ссылканадокумент", "идентификатордокумента", "documentid", "documentstablereference"},
    "document_line_number": {"номерстроки", "номерпозиции", "linenumber", "documentlinenumber"},
}
_HEADER_ALIAS_FIELDS: dict[str, tuple[str, ...]] = {}
for _alias_field, _alias_values in FIELD_ALIASES.items():
    for _alias_value in _alias_values:
        _HEADER_ALIAS_FIELDS[_alias_value] = tuple(sorted({
            *_HEADER_ALIAS_FIELDS.get(_alias_value, ()), _alias_field,
        }))

EVENT_FIELDS = (
    "quantity", "reported_unit_price_gross", "amount_gross", "document_date",
    "document_type", "document_reference", "counterparty", "contract",
)


class OneCImportError(ValueError):
    """An import error safe to show to the administrator."""


@dataclass(frozen=True)
class ParsedEvent:
    item_key: str
    item_code: str | None
    item_name: str
    raw_unit: str
    unit_family: str | None
    identity_quality: str
    group_number: int | None
    source_row: int
    document_date: str | None
    document_type: str
    document_reference: str
    counterparty: str
    contract: str
    quantity: str | None
    reported_unit_price_gross: str | None
    effective_unit_price_gross: str | None
    amount_gross: str | None
    price_usable: bool
    optional_facts: dict[str, str | None]
    source_facts: dict[str, str | None]
    operation_kind: str = ""
    operation_status: str = ""
    operation_basis: str = ""


def _document_line_identity_key(event: ParsedEvent) -> str | None:
    stable_reference = event.source_facts.get("document_stable_reference")
    line_number = event.source_facts.get("document_line_number")
    stable_reference = stable_reference.strip() if isinstance(stable_reference, str) else ""
    line_number = line_number.strip() if isinstance(line_number, str) else ""
    if not stable_reference or len(stable_reference) > 512 or not re.fullmatch(r"[0-9]{1,12}", line_number):
        return None
    if int(line_number) < 1:
        return None
    identity = f"{stable_reference}\x1f{int(line_number)}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _document_text_evidence(value: object) -> str | None:
    if value is None:
        return None
    text = unicodedata.normalize("NFKC", str(value)).casefold().replace("ё", "е")
    return " ".join(text.split()) or None


def _document_event_identity_evidence(event: ParsedEvent) -> dict[str, object]:
    facts = event.source_facts
    evidence: dict[str, object] = {
        "item_code": _document_text_evidence(event.item_code),
        "item_name": _document_text_evidence(event.item_name),
        "raw_unit": _document_text_evidence(event.raw_unit),
        "source_item_code": _document_text_evidence(facts.get("item_code")),
        "source_item_name": _document_text_evidence(facts.get("item_name")),
        "source_unit": _document_text_evidence(facts.get("unit")),
        "document_date": _document_text_evidence(event.document_date),
        "document_type": _document_text_evidence(event.document_type),
        "document_reference": _document_text_evidence(event.document_reference),
        "counterparty": _document_text_evidence(event.counterparty),
        "contract": _document_text_evidence(event.contract),
        "operation_kind": event.operation_kind,
        "operation_status": event.operation_status,
        "operation_basis": event.operation_basis,
        "currency_status": facts.get("currency_status"),
        "currency_code": facts.get("currency_code"),
        "currency_basis": facts.get("currency_basis"),
        "currency_source_value": _document_text_evidence(facts.get("currency_source_value")),
        "group_currency_source_value": _document_text_evidence(facts.get("group_currency_source_value")),
        "tax_basis_status": facts.get("tax_basis_status"),
        "tax_basis": facts.get("tax_basis"),
        "tax_basis_basis": facts.get("tax_basis_basis"),
        "vat_rate_source_value": _document_text_evidence(facts.get("vat_rate_source_value")),
        "reported_unit_price_header": _document_text_evidence(facts.get("reported_unit_price_header")),
        "amount_header": _document_text_evidence(facts.get("amount_header")),
        "tax_basis_evidence": facts.get("tax_basis_evidence"),
    }
    for field, parsed_value in (
        ("quantity", event.quantity),
        ("reported_unit_price_gross", event.reported_unit_price_gross),
        ("amount_gross", event.amount_gross),
        ("effective_unit_price_gross", event.effective_unit_price_gross),
    ):
        if field == "effective_unit_price_gross":
            status = "valid" if parsed_value is not None else "missing"
            raw_value = None
        else:
            status = facts.get(f"{field}_parse_status") or ("valid" if parsed_value is not None else "missing")
            raw_value = facts.get(field)
        if status == "valid" and parsed_value is not None:
            normalized_value: object = _document_text_evidence(parsed_value)
        else:
            normalized_value = _document_text_evidence(raw_value)
        evidence[field] = {"status": status, "value": normalized_value}
    for field in (
        "article", "manufacturer", "characteristic", "supplier_code", "supplier_inn",
        "vat_rate", "currency", "organization", "warehouse",
    ):
        evidence[field] = _document_text_evidence(facts.get(field))
    return evidence


def _classify_document_line_identities(events: list[ParsedEvent]) -> dict[int, dict[str, object]]:
    """Link only exact repeated stable document-line identities; never collapse source rows."""
    keyed: dict[str, list[ParsedEvent]] = {}
    unverified: list[ParsedEvent] = []
    for event in events:
        key = _document_line_identity_key(event)
        if key is not None:
            keyed.setdefault(key, []).append(event)
        else:
            unverified.append(event)

    result: dict[int, dict[str, object]] = {}
    for event in unverified:
        result[event.source_row] = {
            "status": "unverified",
            "basis": "stable_document_reference_or_line_missing_or_invalid",
            "key_sha256": None,
            "conflict_fields": [],
            "related_source_rows": [],
            "related_source_count": 0,
        }
    for key, same_line in keyed.items():
        if len(same_line) == 1:
            status = "unique"
            basis = "stable_document_line_unique"
            conflict_fields: list[str] = []
        else:
            baseline = _document_event_identity_evidence(same_line[0])
            conflicting_fields: set[str] = set()
            for candidate in same_line[1:]:
                candidate_evidence = _document_event_identity_evidence(candidate)
                conflicting_fields.update(
                    field for field, baseline_value in baseline.items()
                    if json.dumps(candidate_evidence.get(field), ensure_ascii=False, sort_keys=True)
                    != json.dumps(baseline_value, ensure_ascii=False, sort_keys=True)
                )
            conflict_fields = sorted(conflicting_fields)
            status = "conflict" if conflict_fields else "duplicate_proven"
            basis = "stable_document_line_conflicting_evidence" if conflict_fields else "repeated_stable_document_line_exact_match"
        related_source_rows = [candidate.source_row for candidate in same_line]
        classification = {
            "status": status,
            "basis": basis,
            "key_sha256": key,
            "conflict_fields": conflict_fields,
            "related_source_rows": related_source_rows[:MAX_WARNING_EXAMPLES],
            "related_source_count": len(related_source_rows),
        }
        result.update({candidate.source_row: classification for candidate in same_line})
    return result


@dataclass(frozen=True)
class ParsedSourceRow:
    source_row: int
    role: str
    status: str
    classification_basis: dict[str, object]
    group_number: int | None
    group_id: str | None
    event_id: str | None
    evidence_sha256: str
    evidence_cell_count: int

    def to_dict(self) -> dict[str, object]:
        return {
            "source_row": self.source_row,
            "role": self.role,
            "status": self.status,
            "classification_basis": self.classification_basis,
            "group_number": self.group_number,
            "group_id": self.group_id,
            "event_id": self.event_id,
            "evidence_sha256": self.evidence_sha256,
            "evidence_cell_count": self.evidence_cell_count,
        }


@dataclass(frozen=True)
class _GroupContext:
    item_code: str | None
    item_name: str
    raw_unit: str
    group_number: int
    raw_label: str
    optional_facts: dict[str, str | None]
    source_facts: dict[str, str | None]
    parent_path: tuple["_HierarchyNode", ...] = ()
    hierarchy_depth: int = 0
    source_row: int = 0


@dataclass(frozen=True)
class _HierarchyNode:
    group_number: int
    group_id: str
    source_row: int
    label: str
    role: str
    depth: int

    def to_dict(self) -> dict[str, object]:
        return {
            "group_number": self.group_number,
            "group_id": self.group_id,
            "source_row": self.source_row,
            "label": self.label,
            "role": self.role,
            "depth": self.depth,
        }


@dataclass(frozen=True)
class _WorkbookSection:
    section_index: int
    section_id: str
    start_row: int
    layout_type: str
    signature: str
    group_headers: tuple[str, ...]
    event_headers: tuple[str, ...]
    group_header_signature: str | None
    event_header_signature: str
    group_mapping: dict[str, int | None]
    event_mapping: dict[str, int | None]
    two_level: bool
    plan_region_id: str | None = None


@dataclass
class ParsedWorkbook:
    filename: str
    file_sha256: str
    sheet_name: str
    header_row: int
    headers: list[str]
    header_signature: str
    layout_type: str
    field_mapping: dict[str, int | None]
    group_header_row: int | None
    event_header_row: int | None
    group_headers: list[str]
    group_field_mapping: dict[str, int | None]
    event_field_mapping: dict[str, int | None]
    group_header_signature: str | None
    event_header_signature: str
    item_name_parse_strategy: str
    events: list[ParsedEvent]
    item_count: int
    group_count: int
    physical_row_count: int
    distinct_counterparty_count: int
    unit_vocabulary_count: int
    period_start: str | None
    period_end: str | None
    document_type_counts: dict[str, int]
    document_type_other_event_count: int
    supplier_missing_count: int
    unusable_price_count: int
    missing_code_count: int
    repeated_display_label_count: int
    normalized_display_collision_count: int
    code_conflict_count: int
    skipped_row_count: int
    warnings: list[dict]
    row_ledger: list[ParsedSourceRow]
    row_ledger_interpretation_sha256: str
    row_ledger_sha256: str

    def summary(self) -> dict:
        return {
            "sheet_name": self.sheet_name,
            "header_row": self.header_row,
            "layout_type": self.layout_type,
            "group_header_row": self.group_header_row,
            "event_header_row": self.event_header_row,
            "period_start": self.period_start,
            "period_end": self.period_end,
            "item_count": self.item_count,
            "group_count": self.group_count,
            "physical_row_count": self.physical_row_count,
            "distinct_counterparty_count": self.distinct_counterparty_count,
            "unit_vocabulary_count": self.unit_vocabulary_count,
            "event_count": len(self.events),
            "usable_price_event_count": sum(event.price_usable for event in self.events),
            "supplier_missing_count": self.supplier_missing_count,
            "unusable_price_count": self.unusable_price_count,
            "missing_code_count": self.missing_code_count,
            "repeated_display_label_count": self.repeated_display_label_count,
            "normalized_display_collision_count": self.normalized_display_collision_count,
            "code_conflict_count": self.code_conflict_count,
            "skipped_row_count": self.skipped_row_count,
            "document_type_counts": self.document_type_counts,
            "document_type_other_event_count": self.document_type_other_event_count,
            "warning_count": len(self.warnings),
            "warnings": self.warnings[:MAX_WARNING_EXAMPLES],
        }

    def sample(self) -> list[dict]:
        def short(value: str | None, limit: int = 240) -> str | None:
            return value[:limit] if value is not None else None

        return [
            {
                "source_row": event.source_row,
                "item_name": short(event.item_name),
                "item_code_present": bool(event.item_code),
                "unit": short(event.raw_unit, 80),
                "document_date": event.document_date,
                "document_type": short(event.document_type, 120),
                "quantity": short(event.quantity, 80),
                "reported_unit_price_gross": short(event.reported_unit_price_gross, 80),
                "effective_unit_price_gross": short(event.effective_unit_price_gross, 80),
                "amount_gross": short(event.amount_gross, 80),
                "price_usable": event.price_usable,
            }
            for event in self.events[:MAX_PREVIEW_ROWS]
        ]


@dataclass(frozen=True)
class _XlsxPreflightResult:
    normalized_path: Path | None
    worksheet_bounds: dict[str, tuple[int, int, int, int]]
    worksheet_merged_ranges: dict[str, tuple[tuple[int, int, int, int], ...]]


def _header_key(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold().replace("ё", "е")
    return re.sub(r"[^a-zа-я0-9]+", "", text)


def _mapped_header(headers, mapping: dict[str, int | None], field: str) -> str | None:
    index = mapping.get(field)
    if not isinstance(index, int) or index < 0 or index >= len(headers):
        return None
    return str(headers[index])


def _tax_header_basis(value: object) -> str:
    key = _header_key(value)
    # These names mirror internal persistence fields; they are not source
    # evidence that the report expressed a VAT-inclusive amount.
    if key in {"reportedunitpricegross", "amountgross"}:
        return "unknown"
    if any(token in key for token in ("безндс", "безучетандс", "нетто", "excludingvat", "vatexcluded", "netunitprice", "amountnet", "netamount")):
        return "net_excluding_vat"
    if any(token in key for token in ("сндс", "сучетомндс", "брутто", "includingvat", "vatincluded", "grossunitprice", "unitpricegross", "grossamount", "amountgross")):
        return "gross_including_vat"
    return "unknown"


def _tax_status_basis(value: object) -> str:
    key = _header_key(value)
    if key in {"безндс", "ндсотсутствует", "необлагаетсяндс", "ндснеоблагается"}:
        return "net_excluding_vat"
    if key in {"сндс", "включаяндс", "втомчислендс"}:
        return "gross_including_vat"
    return "unknown"


def classify_source_tax_basis(source_facts: dict[str, object]) -> dict[str, object]:
    """Classify the selected historical price basis only from explicit source evidence."""
    price_header = source_facts.get("reported_unit_price_header")
    amount_header = source_facts.get("amount_header")
    vat_value = source_facts.get("vat_rate_source_value")
    group_vat_value = source_facts.get("group_vat_rate")
    price_present = source_facts.get("reported_unit_price_gross") not in (None, "")
    amount_present = source_facts.get("amount_gross") not in (None, "")
    price_basis = _tax_header_basis(price_header) if price_present else "unknown"
    amount_basis = _tax_header_basis(amount_header) if amount_present else "unknown"
    vat_basis = _tax_status_basis(vat_value)
    group_vat_basis = _tax_status_basis(group_vat_value)

    evidence = [
        ["reported_unit_price_header", price_header],
        ["amount_header", amount_header],
        ["vat_rate_source_value", vat_value],
        ["group_vat_rate_source_value", group_vat_value],
    ]
    recognized = [basis for basis in (price_basis, amount_basis, vat_basis, group_vat_basis) if basis != "unknown"]
    has_conflict = (
        price_basis != "unknown" and amount_basis != "unknown" and price_basis != amount_basis
    ) or any(basis != recognized[0] for basis in recognized[1:])
    if has_conflict:
        status, basis, reason = "conflict", "unknown", (
            "price_amount_header_conflict"
            if price_basis != "unknown" and amount_basis != "unknown" and price_basis != amount_basis
            else "group_event_vat_status_conflict"
            if group_vat_basis != "unknown" and any(
                value != group_vat_basis for value in (price_basis, amount_basis, vat_basis)
                if value != "unknown"
            )
            else "price_header_vat_status_conflict"
        )
    else:
        # The rate (for example, 20%) is deliberately not evidence of whether
        # the selected amount includes VAT. Both populated financial columns
        # must be explicit and agree before a derived amount/quantity price is usable.
        required = [
            price_basis if price_present else None,
            amount_basis if amount_present else None,
        ]
        required = [value for value in required if value is not None]
        if vat_basis != "unknown":
            required.append(vat_basis)
        if group_vat_basis != "unknown":
            required.append(group_vat_basis)
        if required and all(value == required[0] for value in required) and all(value != "unknown" for value in required):
            status, basis = "confirmed", required[0]
            reason = "explicit_matching_source_tax_evidence"
        else:
            status, basis, reason = "unknown", "unknown", "tax_basis_not_explicit_or_incomplete"
    return {
        "tax_basis_status": status,
        "tax_basis": basis,
        "tax_basis_basis": reason,
        "tax_basis_evidence": evidence,
        "group_vat_rate_source_value": group_vat_value,
    }


def _display_repeat_key(value: object) -> str:
    """Normalize case and whitespace while preserving meaningful punctuation."""
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return " ".join(text.split())


def _effective_unit_price(amount: Decimal | None, quantity: Decimal | None, reported_price: Decimal | None) -> Decimal | None:
    if any(value is not None and not value.is_finite() for value in (amount, quantity, reported_price)):
        return None
    if amount is None or quantity is None or quantity <= 0:
        return reported_price
    # Use an isolated, explicit context so application code cannot change the
    # persisted 50-significant-digit representation by mutating getcontext().
    context = Context(
        prec=EFFECTIVE_UNIT_PRICE_PRECISION,
        rounding=ROUND_HALF_EVEN,
        Emin=-999_999,
        Emax=999_999,
    )
    try:
        with localcontext(context):
            result = amount / quantity
    except (DecimalException, OverflowError):
        return None
    return result if result.is_finite() else None


def header_signature(headers: list[str]) -> str:
    normalized = [_header_key(value) for value in headers]
    payload = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _header_candidates(headers: list[str]) -> dict[str, list[int]]:
    result: dict[str, list[int]] = {}
    for index, label in enumerate(headers):
        for field in _HEADER_ALIAS_FIELDS.get(_header_key(label), ()):
            result.setdefault(field, []).append(index)
    return result


def _ambiguous_header_fields(headers: list[str]) -> dict[str, list[int]]:
    return {
        field: indexes
        for field, indexes in _header_candidates(headers).items()
        if len(indexes) > 1
    }


def _role_header_ambiguities(group_headers: list[str], event_headers: list[str]) -> dict[str, dict[str, list[int]]]:
    return {
        "group": _ambiguous_header_fields(group_headers),
        "event": _ambiguous_header_fields(event_headers),
    }


def _header_mapping(headers: list[str]) -> dict[str, int | None]:
    candidates = _header_candidates(headers)
    return {
        field: candidates[field][0] if len(candidates.get(field, [])) == 1 else None
        for field in FIELD_NAMES
    }


def _warehouse_header_ambiguous(headers: list[str]) -> bool:
    return sum(_header_key(label) in FIELD_ALIASES["warehouse"] for label in headers) > 1


def _relationship_mentions_lowercase_shared_strings(archive: zipfile.ZipFile) -> bool:
    member = "xl/_rels/workbook.xml.rels"
    try:
        root = ElementTree.fromstring(archive.read(member))
    except (KeyError, ElementTree.ParseError):
        return False
    for relationship in root:
        rel_type = str(relationship.attrib.get("Type") or "").casefold()
        target = str(relationship.attrib.get("Target") or "")
        if rel_type.endswith("/sharedstrings"):
            return target.replace("\\", "/").endswith("sharedStrings.xml")
    return False


def _local_xml_name(tag: object) -> str:
    return str(tag).rsplit("}", 1)[-1]


def _resolve_package_target(base_dir: str, target: str) -> str:
    target = target.replace("\\", "/")
    part = posixpath.normpath(
        target.lstrip("/") if target.startswith("/") else posixpath.join(base_dir, target)
    )
    if part in {"", ".", ".."} or part.startswith("../"):
        raise OneCImportError("Структура связей XLSX содержит путь вне архива.")
    return part


def _relationships(archive: zipfile.ZipFile, part: str, members: dict[str, str]) -> dict[str, tuple[str, str]]:
    member = members.get(part)
    if member is None:
        raise OneCImportError("Структура связей XLSX неполная.")
    try:
        root = ElementTree.fromstring(archive.read(member))
    except (KeyError, ElementTree.ParseError, OSError, zipfile.BadZipFile) as exc:
        raise OneCImportError("Метаданные связей XLSX повреждены.") from exc
    if _local_xml_name(root.tag) != "Relationships":
        raise OneCImportError("Метаданные связей XLSX повреждены.")
    result: dict[str, tuple[str, str]] = {}
    for node in root:
        if _local_xml_name(node.tag) != "Relationship":
            continue
        relationship_id = str(node.attrib.get("Id") or "")
        relationship_type = str(node.attrib.get("Type") or "")
        target = str(node.attrib.get("Target") or "")
        if (
            not relationship_id
            or not relationship_type
            or not target
            or str(node.attrib.get("TargetMode") or "").casefold() == "external"
            or relationship_id in result
        ):
            raise OneCImportError("Метаданные связей XLSX повреждены или не поддерживаются.")
        result[relationship_id] = (relationship_type, target)
    return result


def _parse_excel_cell_reference(reference: str, *, sheet_name: str) -> tuple[int, int]:
    match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]*)", reference)
    if match is None:
        raise OneCImportError(f"Лист «{sheet_name}» содержит некорректную координату ячейки.")
    if len(match.group(2)) > 7:
        raise OneCImportError(f"Лист «{sheet_name}» содержит координату за пределами XLSX.")
    column = 0
    for letter in match.group(1):
        column = column * 26 + ord(letter) - ord("A") + 1
    row = int(match.group(2))
    if row > MAX_EXCEL_ROWS or column > MAX_EXCEL_COLUMNS:
        raise OneCImportError(f"Лист «{sheet_name}» содержит координату за пределами XLSX.")
    return row, column


def _cell_has_stored_value(cell: ElementTree.Element) -> bool:
    for child in cell:
        child_name = _local_xml_name(child.tag)
        if child_name == "f":
            return True
        if child_name == "v" and child.text not in (None, ""):
            return True
        if child_name == "is" and any(
            _local_xml_name(text_node.tag) == "t" and text_node.text not in (None, "")
            for text_node in child.iter()
        ):
            return True
    return False


def _scan_worksheet_bounds(
    archive: zipfile.ZipFile, member: str, *, sheet_name: str,
) -> tuple[tuple[int, int, int, int], tuple[tuple[int, int, int, int], ...]]:
    """Stream worksheet XML and derive bounds from value-bearing cell coordinates."""
    stack: list[ElementTree.Element] = []
    row_number: int | None = None
    row_active = False
    last_row_number = 0
    last_column_number = 0
    min_row = min_column = MAX_EXCEL_ROWS + 1
    max_row = max_column = 0
    worksheet_seen = False
    sheet_data_seen = False
    dimension_seen = False
    merge_cells_seen = False
    merged_ranges: list[tuple[int, int, int, int]] = []
    try:
        with archive.open(member) as source:
            for event, element in ElementTree.iterparse(source, events=("start", "end")):
                name = _local_xml_name(element.tag)
                if event == "start":
                    parent_name = _local_xml_name(stack[-1].tag) if stack else ""
                    if not stack:
                        worksheet_seen = name == "worksheet"
                        if not worksheet_seen:
                            raise OneCImportError(f"Компонент листа «{sheet_name}» имеет неподдерживаемую XML-структуру.")
                    if name == "sheetData" and parent_name == "worksheet":
                        if sheet_data_seen:
                            raise OneCImportError(f"Лист «{sheet_name}» содержит повторные области данных.")
                        sheet_data_seen = True
                    if name == "dimension" and parent_name == "worksheet":
                        if dimension_seen:
                            raise OneCImportError(f"Лист «{sheet_name}» содержит повторные метаданные диапазона.")
                        dimension_seen = True
                        reference = element.attrib.get("ref")
                        try:
                            parsed_dimension = range_boundaries(reference) if reference else None
                        except (TypeError, ValueError):
                            parsed_dimension = None
                        if (
                            parsed_dimension is None
                            or len(parsed_dimension) != 4
                            or any(type(value) is not int for value in parsed_dimension)
                            or parsed_dimension[0] < 1 or parsed_dimension[1] < 1
                            or parsed_dimension[2] > MAX_EXCEL_COLUMNS
                            or parsed_dimension[3] > MAX_EXCEL_ROWS
                        ):
                            raise OneCImportError(
                                f"Лист «{sheet_name}»: атрибут dimension повреждён; полноту чтения подтвердить нельзя."
                            )
                    if name == "mergeCells" and parent_name == "worksheet":
                        if merge_cells_seen:
                            raise OneCImportError(f"Лист «{sheet_name}» содержит повторный список объединённых ячеек.")
                        merge_cells_seen = True
                    if name == "mergeCell":
                        if parent_name != "mergeCells":
                            raise OneCImportError(f"Лист «{sheet_name}» содержит некорректную объединённую ячейку.")
                        reference = element.attrib.get("ref")
                        try:
                            merge_bounds = range_boundaries(reference) if reference else None
                        except (TypeError, ValueError):
                            merge_bounds = None
                        if (
                            merge_bounds is None
                            or len(merge_bounds) != 4
                            or any(type(value) is not int for value in merge_bounds)
                            or merge_bounds[0] < 1 or merge_bounds[1] < 1
                            or merge_bounds[2] > MAX_EXCEL_COLUMNS or merge_bounds[3] > MAX_EXCEL_ROWS
                            or merge_bounds[2] < merge_bounds[0] or merge_bounds[3] < merge_bounds[1]
                            or merge_bounds[0] == merge_bounds[2] and merge_bounds[1] == merge_bounds[3]
                        ):
                            raise OneCImportError(f"Лист «{sheet_name}» содержит некорректный диапазон объединения.")
                        if len(merged_ranges) <= MAX_MERGED_RANGES_FOR_EVIDENCE:
                            merged_ranges.append(merge_bounds)
                    if name == "row":
                        if parent_name != "sheetData":
                            raise OneCImportError(f"Лист «{sheet_name}» содержит строку вне области данных.")
                        if row_active:
                            raise OneCImportError(f"Лист «{sheet_name}» содержит вложенные строки XLSX.")
                        row_active = True
                        raw_row = element.attrib.get("r")
                        if raw_row is not None:
                            if len(raw_row) > 7 or not re.fullmatch(r"[1-9][0-9]*", raw_row):
                                raise OneCImportError(f"Лист «{sheet_name}» содержит некорректный номер строки.")
                            row_number = int(raw_row)
                        else:
                            # Match openpyxl's read-only parser: omitted row
                            # references continue from the preceding row.
                            row_number = last_row_number + 1
                        if row_number > MAX_EXCEL_ROWS or row_number <= last_row_number:
                            raise OneCImportError(f"Лист «{sheet_name}» содержит некорректный номер строки.")
                        last_row_number = row_number
                        last_column_number = 0
                        row_columns: set[int] = set()
                    stack.append(element)
                    continue

                if name == "c":
                    parent = stack[-2] if len(stack) > 1 else None
                    if parent is None or _local_xml_name(parent.tag) != "row" or not row_active:
                        raise OneCImportError(f"Лист «{sheet_name}» содержит ячейку вне корректной строки.")
                    reference = element.attrib.get("r")
                    significant = _cell_has_stored_value(element)
                    if reference is None:
                        # Match openpyxl's read-only parser: a cell without
                        # @r follows the prior cell's column, or starts at A.
                        cell_column = last_column_number + 1
                        cell_row = row_number
                    else:
                        cell_row, cell_column = _parse_excel_cell_reference(reference, sheet_name=sheet_name)
                    if cell_row != row_number:
                        raise OneCImportError(
                            f"Лист «{sheet_name}» содержит координату ячейки, не совпадающую с номером строки."
                        )
                    if cell_column > MAX_EXCEL_COLUMNS:
                        raise OneCImportError(f"Лист «{sheet_name}» содержит координату за пределами XLSX.")
                    if cell_column in row_columns:
                        raise OneCImportError(
                            f"Лист «{sheet_name}» содержит повторные координаты ячеек."
                        )
                    row_columns.add(cell_column)
                    last_column_number = cell_column
                    if significant:
                        min_row = min(min_row, row_number)
                        min_column = min(min_column, cell_column)
                        max_row = max(max_row, row_number)
                        max_column = max(max_column, cell_column)
                    if parent is not None:
                        parent.remove(element)
                    element.clear()
                elif name == "row":
                    parent = stack[-2] if len(stack) > 1 else None
                    if parent is not None and _local_xml_name(parent.tag) == "sheetData":
                        if not row_active:
                            raise OneCImportError(f"Лист «{sheet_name}» содержит некорректную строку XLSX.")
                        row_active = False
                        row_number = None
                        parent.remove(element)
                        element.clear()
                    else:
                        element.clear()
                elif not any(_local_xml_name(ancestor.tag) == "c" for ancestor in stack[:-1]):
                    parent = stack[-2] if len(stack) > 1 else None
                    if parent is not None:
                        parent.remove(element)
                    element.clear()
                stack.pop()
    except OneCImportError:
        raise
    except (ElementTree.ParseError, KeyError, OSError, EOFError, zipfile.BadZipFile, RuntimeError) as exc:
        raise OneCImportError(
            f"Не удалось проверить XML листа «{sheet_name}»; полноту чтения подтвердить нельзя."
        ) from exc
    if not worksheet_seen:
        raise OneCImportError(f"Компонент листа «{sheet_name}» имеет неподдерживаемую XML-структуру.")
    if max_row == 0:
        return (1, 1, 1, 1), tuple(merged_ranges)
    return (min_row, min_column, max_row, max_column), tuple(merged_ranges)


def _scan_workbook_worksheets(
    archive: zipfile.ZipFile, members: dict[str, str],
) -> tuple[
    dict[str, tuple[int, int, int, int]],
    dict[str, tuple[tuple[int, int, int, int], ...]],
]:
    root_relationships = _relationships(archive, "_rels/.rels", members)
    office_document = [
        target for relationship_type, target in root_relationships.values()
        if relationship_type.casefold().endswith("/officedocument")
    ]
    if len(office_document) != 1:
        raise OneCImportError("В книге XLSX не удалось однозначно определить workbook.")
    workbook_part = _resolve_package_target("", office_document[0])
    workbook_member = members.get(workbook_part)
    if workbook_member is None:
        raise OneCImportError("В книге XLSX отсутствует workbook.")
    workbook_relationship_part = posixpath.join(
        posixpath.dirname(workbook_part), "_rels", posixpath.basename(workbook_part) + ".rels",
    )
    workbook_relationships = _relationships(archive, workbook_relationship_part, members)
    sheet_entries: list[tuple[str, str]] = []
    stack: list[str] = []
    try:
        with archive.open(workbook_member) as source:
            for event, element in ElementTree.iterparse(source, events=("start", "end")):
                name = _local_xml_name(element.tag)
                if event == "start":
                    stack.append(name)
                    continue
                if name == "sheet" and len(stack) > 1 and stack[-2] == "sheets":
                    sheet_name = str(element.attrib.get("name") or "")
                    relationship_id = str(element.attrib.get(f"{{{_OFFICE_REL_NS}}}id") or "")
                    if not sheet_name or not relationship_id:
                        raise OneCImportError("Метаданные листов XLSX повреждены.")
                    sheet_entries.append((sheet_name, relationship_id))
                element.clear()
                stack.pop()
    except OneCImportError:
        raise
    except (ElementTree.ParseError, KeyError, OSError, EOFError, zipfile.BadZipFile, RuntimeError) as exc:
        raise OneCImportError("Метаданные листов XLSX повреждены.") from exc
    if not sheet_entries or len({name for name, _relationship_id in sheet_entries}) != len(sheet_entries):
        raise OneCImportError("Метаданные листов XLSX пусты или содержат повторные имена.")

    bounds: dict[str, tuple[int, int, int, int]] = {}
    merged_ranges: dict[str, tuple[tuple[int, int, int, int], ...]] = {}
    used_parts: set[str] = set()
    base_dir = posixpath.dirname(workbook_part)
    for sheet_name, relationship_id in sheet_entries:
        relationship = workbook_relationships.get(relationship_id)
        if relationship is None:
            raise OneCImportError("Для листа XLSX отсутствует запись связи.")
        relationship_type, target = relationship
        if relationship_type.casefold().endswith("/worksheet"):
            part = _resolve_package_target(base_dir, target)
            member = members.get(part)
            if member is None or part in used_parts:
                raise OneCImportError("Компонент листа XLSX отсутствует или связан несколько раз.")
            used_parts.add(part)
            bounds[sheet_name], merged_ranges[sheet_name] = _scan_worksheet_bounds(
                archive, member, sheet_name=sheet_name,
            )
    return bounds, merged_ranges


def _preflight_xlsx_with_bounds(path: Path) -> _XlsxPreflightResult:
    """Validate package limits and worksheet coordinates without trusting dimensions."""
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise OneCImportError("Файл не является корректной книгой XLSX.") from exc
    with archive:
        infos = archive.infolist()
        if not infos or len(infos) > MAX_ZIP_MEMBERS:
            raise OneCImportError("Архив XLSX содержит недопустимое число компонентов.")
        total_uncompressed = 0
        names: set[str] = set()
        folded_names: set[str] = set()
        member_lookup: dict[str, str] = {}
        for info in infos:
            name = info.filename.replace("\\", "/")
            parts = Path(name).parts
            if name.startswith("/") or ".." in parts or name in names or (parts and ":" in parts[0]) or "\x00" in name:
                raise OneCImportError("Архив XLSX содержит небезопасные или повторные компоненты.")
            if name.casefold() in folded_names:
                raise OneCImportError("Архив XLSX содержит повторные компоненты без учёта регистра.")
            names.add(name)
            folded_names.add(name.casefold())
            member_lookup[name] = info.filename
            if info.file_size < 0 or info.compress_size < 0:
                raise OneCImportError("Архив XLSX повреждён.")
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
                raise OneCImportError("Распакованный размер XLSX превышает допустимый предел.")
            if info.file_size > 1024 and (info.compress_size == 0 or info.file_size / info.compress_size > MAX_COMPRESSION_RATIO):
                raise OneCImportError("Коэффициент сжатия XLSX превышает допустимый предел.")
            lower = name.casefold()
            if "vbaproject.bin" in lower or lower.startswith("xl/externallinks/"):
                raise OneCImportError("Книги с макросами или внешними ссылками не поддерживаются.")
            if name.endswith(".rels"):
                if info.file_size > 1_048_576:
                    raise OneCImportError("Метаданные связей XLSX превышают допустимый размер.")
                try:
                    relationship_root = ElementTree.fromstring(archive.read(info))
                except ElementTree.ParseError as exc:
                    raise OneCImportError("Метаданные XLSX повреждены.") from exc
                if any(str(node.attrib.get("TargetMode", "")).casefold() == "external" for node in relationship_root):
                    raise OneCImportError("Внешние ссылки в XLSX не поддерживаются.")

        worksheet_bounds, worksheet_merged_ranges = _scan_workbook_worksheets(archive, member_lookup)
        canonical = "xl/sharedStrings.xml"
        case_variants = [info for info in infos if info.filename.casefold() == canonical.casefold()]
        if canonical in names or not case_variants or not _relationship_mentions_lowercase_shared_strings(archive):
            return _XlsxPreflightResult(None, worksheet_bounds, worksheet_merged_ranges)
        if len(case_variants) != 1 or case_variants[0].filename != "xl/SharedStrings.xml":
            raise OneCImportError("Несовпадение регистра компонента sharedStrings не поддерживается.")
        fd, temp_name = tempfile.mkstemp(prefix="averon-onec-normalized-", suffix=".xlsx", dir=path.parent)
        os.close(fd)
        normalized_path = Path(temp_name)
        try:
            with zipfile.ZipFile(normalized_path, "w") as output:
                output.comment = archive.comment
                for info in infos:
                    replacement = info
                    if info.filename == "xl/SharedStrings.xml":
                        replacement = copy.copy(info)
                        replacement.filename = "xl/sharedStrings.xml"
                        replacement.orig_filename = "xl/sharedStrings.xml"
                    with archive.open(info, "r") as source, output.open(replacement, "w") as destination:
                        while chunk := source.read(1024 * 1024):
                            destination.write(chunk)
            return _XlsxPreflightResult(normalized_path, worksheet_bounds, worksheet_merged_ranges)
        except Exception:
            normalized_path.unlink(missing_ok=True)
            raise


def preflight_xlsx(path: Path) -> Path | None:
    """Validate package safety and physical worksheet coordinates."""
    return _preflight_xlsx_with_bounds(path).normalized_path


def _open_workbook(path: Path):
    preflight = _preflight_xlsx_with_bounds(path)
    normalized = preflight.normalized_path
    workbook = None
    try:
        workbook = load_workbook(normalized or path, read_only=True, data_only=False, keep_links=False)
        for sheet in workbook.worksheets:
            bounds = preflight.worksheet_bounds.get(sheet.title)
            if bounds is None:
                raise OneCImportError("Не удалось проверить физические границы листа XLSX.")
            min_row, min_column, max_row, max_column = bounds
            # Read-only openpyxl otherwise treats worksheet.dimension as a
            # hard iterator boundary. Replace all four cached bounds with the
            # coordinates verified from worksheet XML.
            sheet.reset_dimensions()
            sheet._min_row = min_row
            sheet._min_column = min_column
            sheet._max_row = max_row
            sheet._max_column = max_column
        workbook._averon_worksheet_merged_ranges = preflight.worksheet_merged_ranges
        return workbook, normalized
    except OneCImportError:
        if workbook is not None:
            workbook.close()
        if normalized:
            normalized.unlink(missing_ok=True)
        raise
    except Exception as exc:
        if workbook is not None:
            workbook.close()
        if normalized:
            normalized.unlink(missing_ok=True)
        raise OneCImportError("Не удалось прочитать книгу XLSX. Проверьте формат и структуру файла.") from exc


def _check_data_row_limit(sheet, first_data_row: int) -> None:
    if sheet.max_row is None:
        for data_row_count, _row in enumerate(
            sheet.iter_rows(min_row=first_data_row, values_only=True), start=1,
        ):
            if data_row_count > MAX_ROWS:
                raise OneCImportError(TOO_MANY_ROWS_MESSAGE)
        return
    data_row_count = max(0, sheet.max_row - first_data_row + 1)
    if data_row_count > MAX_ROWS:
        raise OneCImportError(TOO_MANY_ROWS_MESSAGE)


def _header_scan_limit(sheet) -> int:
    return min(MAX_HEADER_SCAN_ROWS, sheet.max_row if sheet.max_row is not None else MAX_HEADER_SCAN_ROWS)


def _detect_header(sheet) -> tuple[int, list[str], dict[str, int | None]]:
    best: tuple[int, int, list[str], dict[str, int | None]] | None = None
    first_complete: tuple[int, list[str], dict[str, int | None]] | None = None
    first_candidate: tuple[int, int, list[str], dict[str, int | None], int] | None = None
    for row_number, row in enumerate(sheet.iter_rows(min_row=1, max_row=MAX_HEADER_SCAN_ROWS, values_only=True), start=1):
        headers = [str(value).strip() if value is not None else "" for value in row]
        if any(len(value) > MAX_HEADER_LENGTH for value in headers):
            # Long data cells can occur inside the bounded header scan. Such a
            # row cannot be a header candidate, but must not reject the sheet.
            continue
        while headers and not headers[-1]:
            headers.pop()
        mapping = _header_mapping(headers)
        present = set(_header_candidates(headers))
        score = len(present)
        core_fields = present.intersection({"quantity", "reported_unit_price_gross", "amount_gross"})
        context_fields = present.intersection({"document_date", "document_type", "document_reference", "counterparty", "contract"})
        core = "item_name" in present and bool(core_fields)
        if core and first_candidate is None:
            first_candidate = (score, row_number, headers, mapping, len(core_fields))
        if "item_name" in present and len(core_fields) >= 2 and context_fields and first_complete is None:
            first_complete = (row_number, headers, mapping)
        if core and (best is None or score > best[0]):
            best = (score, row_number, headers, mapping)
    if first_candidate is not None and best is not None and first_candidate[1] < best[1]:
        if first_candidate[4] >= 2:
            return first_candidate[1], first_candidate[2], first_candidate[3]
        raise OneCImportError(
            f"Строка {first_candidate[1]}: найден ранний заголовок с неполным числовым составом перед более полной секцией. Проверьте структуру отчёта."
        )
    if first_complete is not None and (best is None or first_complete[0] < best[1]):
        return first_complete
    if best is None:
        raise OneCImportError("Не удалось определить строку заголовков. Настройте сопоставление вручную.")
    return best[1], best[2], best[3]


def _fallback_header(sheet) -> tuple[int, list[str], dict[str, int | None]]:
    """Find a bounded candidate header row when none of the aliases are known."""
    best: tuple[int, int, list[str]] | None = None
    for row_number, row in enumerate(sheet.iter_rows(min_row=1, max_row=MAX_HEADER_SCAN_ROWS, values_only=True), start=1):
        headers = [str(value).strip() if value is not None else "" for value in row]
        if any(len(value) > MAX_HEADER_LENGTH for value in headers):
            continue
        while headers and not headers[-1]:
            headers.pop()
        populated = sum(bool(value) for value in headers)
        if populated >= 2 and (best is None or populated > best[0]):
            best = (populated, row_number, headers)
    if best is None:
        raise OneCImportError("В книге не удалось найти строку заголовков для ручного сопоставления.")
    return best[1], best[2], {key: None for key in FIELD_NAMES}


def _header_values(sheet, row_number: int) -> list[str]:
    values = next(sheet.iter_rows(min_row=row_number, max_row=row_number, values_only=True), ())
    headers = [str(value).strip() if value is not None else "" for value in values]
    if any(len(value) > MAX_HEADER_LENGTH for value in headers):
        raise OneCImportError("Заголовок XLSX превышает допустимую длину.")
    return headers[:MAX_COLUMNS]


def _detect_two_level_header(sheet) -> dict | None:
    """Detect an adjacent group-label/event-header pair within the bounded scan."""
    last_row = _header_scan_limit(sheet)
    candidates = []
    for group_row in range(1, last_row):
        event_row = group_row + 1
        try:
            group_headers = _header_values(sheet, group_row)
            event_headers = _header_values(sheet, event_row)
        except OneCImportError:
            # An overlong row is not a candidate header pair. Explicitly
            # selected rows are still rejected by inspect_sheet_mapping().
            continue
        group_mapping = _header_mapping(group_headers)
        group_mapping["warehouse"] = None
        event_mapping = _header_mapping(event_headers)
        group_fields = set(_header_candidates(group_headers))
        event_fields = set(_header_candidates(event_headers))
        core_count = sum(field in event_fields for field in (
            "quantity", "reported_unit_price_gross", "amount_gross",
        ))
        context_count = sum(field in event_fields for field in (
            "document_date", "document_reference", "counterparty", "contract",
        ))
        if "item_name" not in group_fields or core_count < 2 or context_count < 1:
            continue
        # A group label row and the event header row have separate roles. Do not
        # mistake a normal one-row flat header for a pair with item_name repeated.
        if "item_name" in event_fields:
            continue
        score = len(event_fields) + core_count * 4 + context_count
        candidates.append((score, -group_row, {
            "layout_type": "hierarchical_grouped",
            "header_row": event_row,
            "group_header_row": group_row,
            "event_header_row": event_row,
            "headers": event_headers,
            "group_headers": group_headers,
            "field_mapping": event_mapping,
            "group_field_mapping": group_mapping,
            "event_field_mapping": event_mapping,
            "ambiguous_header_fields": _role_header_ambiguities(group_headers, event_headers),
            "warehouse_header_ambiguous": _warehouse_header_ambiguous(event_headers),
            "item_name_parse_strategy": "comma_suffix_unit" if group_mapping.get("unit") is None else "none",
        }))
    if not candidates:
        return None
    # With multiple tables in one sheet, the first confirmed pair starts the
    # report. A later section can contain more optional headings and must not
    # cause earlier rows to be treated as preamble.
    return max(candidates, key=lambda item: item[1])[2]


def _detect_sheet_structure(sheet) -> dict:
    two_level = _detect_two_level_header(sheet)
    if two_level is not None:
        group_headers = two_level["group_headers"]
        event_headers = two_level["headers"]
        two_level["group_header_signature"] = header_signature(group_headers)
        two_level["event_header_signature"] = header_signature(event_headers)
        combined = json.dumps(
            [two_level["group_header_signature"], two_level["event_header_signature"]], separators=(",", ":")
        )
        two_level["header_signature"] = hashlib.sha256(combined.encode("utf-8")).hexdigest()
        two_level["warehouse_header_ambiguous"] = _warehouse_header_ambiguous(event_headers)
        return two_level

    try:
        header_row, headers, mapping = _detect_header(sheet)
    except OneCImportError:
        header_row, headers, mapping = _fallback_header(sheet)
    layout_type = _infer_layout(sheet, header_row, mapping)
    if layout_type == "hierarchical_grouped":
        group_row = event_row = header_row
        group_headers = headers
        group_mapping = dict(mapping)
        group_mapping["warehouse"] = None
        event_mapping = dict(mapping)
        group_sig = header_signature(group_headers)
    else:
        group_row = event_row = None
        group_headers = []
        group_mapping = {key: None for key in FIELD_NAMES}
        event_mapping = dict(mapping)
        group_sig = None
    return {
        "layout_type": layout_type,
        "header_row": header_row,
        "group_header_row": group_row,
        "event_header_row": event_row,
        "headers": headers,
        "group_headers": group_headers,
        "field_mapping": mapping,
        "group_field_mapping": group_mapping,
        "event_field_mapping": event_mapping,
        "ambiguous_header_fields": _role_header_ambiguities(
            group_headers if layout_type == "hierarchical_grouped" else [], headers,
        ),
        "group_header_signature": group_sig,
        "event_header_signature": header_signature(headers),
        "header_signature": header_signature(headers),
        "item_name_parse_strategy": "comma_suffix_unit" if mapping.get("unit") is None else "none",
        "warehouse_header_ambiguous": _warehouse_header_ambiguous(headers),
    }


def inspect_sheet_mapping(
    path: Path,
    sheet_name: str,
    *,
    group_header_row: int | None = None,
    event_header_row: int | None = None,
) -> dict:
    """Return role-specific, bounded headers and mappings for a selected sheet."""
    workbook, normalized = _open_workbook(path)
    try:
        if sheet_name not in workbook.sheetnames:
            raise OneCImportError("Выбранный лист отсутствует в книге.")
        sheet = workbook[sheet_name]
        if (sheet.max_column or 0) > MAX_COLUMNS:
            raise OneCImportError("В листе XLSX слишком много столбцов.")
        if group_header_row is None and event_header_row is None:
            structure = _detect_sheet_structure(sheet)
            data_header_row = structure.get("event_header_row") or structure["header_row"]
            _check_data_row_limit(sheet, data_header_row + 1)
            return {**structure, "sheet_names": list(workbook.sheetnames), "sheet_name": sheet_name}

        selected_event_row = event_header_row or group_header_row
        if selected_event_row is None or selected_event_row > _header_scan_limit(sheet):
            raise OneCImportError("Строка заголовков выходит за допустимый диапазон.")
        automatic = _detect_two_level_header(sheet)
        if automatic and selected_event_row == automatic["event_header_row"] and group_header_row in (None, automatic["group_header_row"]):
            structure = automatic
        elif group_header_row is not None and group_header_row != selected_event_row:
            if group_header_row > _header_scan_limit(sheet):
                raise OneCImportError("Строка заголовков группы выходит за допустимый диапазон.")
            group_headers = _header_values(sheet, group_header_row)
            event_headers = _header_values(sheet, selected_event_row)
            group_mapping = _header_mapping(group_headers)
            group_mapping["warehouse"] = None
            event_mapping = _header_mapping(event_headers)
            group_signature = header_signature(group_headers)
            event_signature = header_signature(event_headers)
            combined = hashlib.sha256(json.dumps([group_signature, event_signature], separators=(",", ":")).encode()).hexdigest()
            structure = {
                "layout_type": "hierarchical_grouped", "header_row": selected_event_row,
                "group_header_row": group_header_row, "event_header_row": selected_event_row,
                "headers": event_headers, "group_headers": group_headers,
                "field_mapping": event_mapping, "group_field_mapping": group_mapping,
                "event_field_mapping": event_mapping, "group_header_signature": group_signature,
                "event_header_signature": event_signature, "header_signature": combined,
                "ambiguous_header_fields": _role_header_ambiguities(group_headers, event_headers),
                "item_name_parse_strategy": "comma_suffix_unit" if group_mapping.get("unit") is None else "none",
                "warehouse_header_ambiguous": _warehouse_header_ambiguous(event_headers),
            }
        else:
            headers = _header_values(sheet, selected_event_row)
            while headers and not headers[-1]:
                headers.pop()
            mapping = _header_mapping(headers)
            layout = _infer_layout(sheet, selected_event_row, mapping)
            if layout == "hierarchical_grouped":
                group_row = event_row = selected_event_row
                group_headers = headers
                group_mapping = dict(mapping)
                group_mapping["warehouse"] = None
                event_mapping = dict(mapping)
                group_signature = header_signature(group_headers)
            else:
                group_row = event_row = None
                group_headers = []
                group_mapping = {key: None for key in FIELD_NAMES}
                event_mapping = dict(mapping)
                group_signature = None
            structure = {
                "layout_type": layout, "header_row": selected_event_row,
                "group_header_row": group_row, "event_header_row": event_row,
                "headers": headers, "group_headers": group_headers,
                "field_mapping": mapping, "group_field_mapping": group_mapping,
                "event_field_mapping": event_mapping, "group_header_signature": group_signature,
                "ambiguous_header_fields": _role_header_ambiguities(
                    group_headers if layout == "hierarchical_grouped" else [], headers,
                ),
                "event_header_signature": header_signature(headers), "header_signature": header_signature(headers),
                "item_name_parse_strategy": "comma_suffix_unit" if mapping.get("unit") is None else "none",
                "warehouse_header_ambiguous": _warehouse_header_ambiguous(headers),
            }
        data_header_row = structure.get("event_header_row") or structure["header_row"]
        _check_data_row_limit(sheet, data_header_row + 1)
        return {**structure, "sheet_names": list(workbook.sheetnames), "sheet_name": sheet_name}
    finally:
        workbook.close()
        if normalized:
            normalized.unlink(missing_ok=True)


def inspect_sheet(path: Path, sheet_name: str, header_row: int | None = None) -> tuple[int, list[str], dict[str, int | None], str]:
    """Compatibility wrapper for callers that only need a single row mapping."""
    structure = inspect_sheet_mapping(path, sheet_name, event_header_row=header_row)
    return (
        structure["header_row"], structure["headers"], structure["field_mapping"], structure["layout_type"],
    )


def _cell_value(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    text = str(value).strip()
    return text if text else None


def _row_has_source_content(cells) -> bool:
    return any(_cell_value(cell.value) is not None for cell in cells)


def _canonical_cell_value(value: object) -> dict[str, str]:
    if isinstance(value, datetime):
        return {"type": "datetime", "value": value.isoformat()}
    if isinstance(value, date):
        return {"type": "date", "value": value.isoformat()}
    if isinstance(value, bool):
        return {"type": "boolean", "value": "true" if value else "false"}
    if isinstance(value, Decimal):
        return {"type": "decimal", "value": str(value)}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value.hex()}
    return {"type": "text", "value": str(value)}


def _row_evidence(sheet_name: str, row_number: int, cells) -> tuple[str, int]:
    present_cells = [
        [cell.coordinate, cell.data_type, _canonical_cell_value(cell.value)]
        for cell in cells if cell.value is not None
    ]
    body = {
        "format": ROW_EVIDENCE_FORMAT,
        "sheet_name": sheet_name,
        "source_row": row_number,
        "cells": present_cells,
    }
    digest = hashlib.sha256(json.dumps(
        body, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")).hexdigest()
    return digest, len(present_cells)


def source_group_id(file_sha256: str, sheet_name: str, group_number: int) -> str:
    sheet_digest = hashlib.sha256(sheet_name.encode("utf-8")).hexdigest()[:16]
    return f"{file_sha256}:{sheet_digest}:group:{group_number}"


def compute_row_ledger_sha256(
    rows: list[ParsedSourceRow],
    *,
    source_sha256: str,
    sheet_name: str,
    parser_version: int,
    interpretation_sha256: str,
) -> str:
    body = {
        "version": ROW_LEDGER_VERSION,
        "evidence_format": ROW_EVIDENCE_FORMAT,
        "source_sha256": source_sha256,
        "sheet_name": sheet_name,
        "parser_version": parser_version,
        "interpretation_sha256": interpretation_sha256,
        "rows": [row.to_dict() for row in rows],
    }
    return hashlib.sha256(json.dumps(
        body, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")).hexdigest()


def compute_interpretation_sha256(configuration: dict[str, object]) -> str:
    return hashlib.sha256(json.dumps(
        configuration, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")).hexdigest()


def verify_row_ledger_source(
    path: Path,
    *,
    sheet_name: str,
    event_header_row: int,
    row_ledger: list[ParsedSourceRow],
) -> None:
    """Verify ledger row coverage and cell digests without reinterpreting business data."""
    expected = {row.source_row: row for row in row_ledger}
    if len(expected) != len(row_ledger):
        raise OneCImportError("Реестр строк содержит повторные номера исходных строк.")
    workbook, normalized = _open_workbook(path)
    try:
        if sheet_name not in workbook.sheetnames:
            raise OneCImportError("Лист для проверки реестра строк отсутствует в оригинальном XLSX.")
        sheet = workbook[sheet_name]
        if (sheet.max_column or 0) > MAX_COLUMNS:
            raise OneCImportError("В листе XLSX слишком много столбцов для проверки реестра строк.")
        _check_data_row_limit(sheet, event_header_row + 1)
        observed: set[int] = set()
        for row_number, cells in enumerate(
            sheet.iter_rows(min_row=1, values_only=False), start=1,
        ):
            if not _row_has_source_content(cells):
                continue
            entry = expected.get(row_number)
            if entry is None:
                raise OneCImportError(
                    f"Реестр строк не покрывает значимую строку XLSX {row_number}."
                )
            digest, cell_count = _row_evidence(sheet_name, row_number, cells)
            if digest != entry.evidence_sha256 or cell_count != entry.evidence_cell_count:
                raise OneCImportError(
                    f"Доказательство содержимого строки XLSX {row_number} не совпадает с реестром."
                )
            observed.add(row_number)
        missing = set(expected) - observed
        if missing:
            raise OneCImportError(
                f"Реестр содержит отсутствующую в оригинальном XLSX строку {min(missing)}."
            )
    finally:
        try:
            workbook.close()
        finally:
            if normalized:
                normalized.unlink(missing_ok=True)


def _source_row_ledger_entry(
    sheet_name: str,
    row_number: int,
    cells,
    *,
    role: str,
    status: str,
    classification_basis: dict[str, object],
    group_number: int | None = None,
    group_id: str | None = None,
    event_id: str | None = None,
) -> ParsedSourceRow:
    evidence_sha256, evidence_cell_count = _row_evidence(sheet_name, row_number, cells)
    return ParsedSourceRow(
        source_row=row_number,
        role=role,
        status=status,
        classification_basis=classification_basis,
        group_number=group_number,
        group_id=group_id,
        event_id=event_id,
        evidence_sha256=evidence_sha256,
        evidence_cell_count=evidence_cell_count,
    )


def _has_mapped_value(row: tuple, mapping: dict[str, int | None], fields: tuple[str, ...]) -> bool:
    return any(
        (index := mapping.get(field)) is not None and index < len(row) and _cell_value(row[index]) is not None
        for field in fields
    )


def _is_numeric_price_value(value: object) -> bool:
    return _parse_decimal(value) is not None


def _shared_group_label_is_text(
    row: tuple,
    group_mapping: dict[str, int | None],
    event_mapping: dict[str, int | None],
) -> bool:
    group_name_index = group_mapping.get("item_name")
    price_index = event_mapping.get("reported_unit_price_gross")
    if group_name_index is None or group_name_index != price_index or group_name_index >= len(row):
        return False
    value = _cell_value(row[group_name_index])
    role_text = unicodedata.normalize("NFKC", value or "").replace("−", "-").strip()
    return bool(
        value
        and _parse_decimal(value) is None
        and any(character.isalpha() for character in value)
        and not re.match(r"^[+-]?[0-9]", role_text)
        and not _NUMERIC_QUALIFIER_RE.search(role_text)
    )


def _has_event_context(
    row: tuple,
    group_mapping: dict[str, int | None],
    event_mapping: dict[str, int | None],
) -> bool:
    if _has_mapped_value(row, event_mapping, (
        "document_date", "document_type", "document_reference", "counterparty", "contract",
        "document_stable_reference", "document_line_number",
    )):
        return True
    event_code_index = event_mapping.get("item_code")
    group_identity_columns = {
        index for field in ("item_name", "item_code", "unit", "article", "manufacturer", "characteristic")
        if (index := group_mapping.get(field)) is not None
    }
    return (
        event_code_index is not None
        and event_code_index not in group_identity_columns
        and event_code_index < len(row)
        and _cell_value(row[event_code_index]) is not None
    )


def _present_mapped_fields(row: tuple, mapping: dict[str, int | None], fields) -> list[str]:
    return [
        field for field in fields
        if (index := mapping.get(field)) is not None
        and index < len(row) and _cell_value(row[index]) is not None
    ]


def _unmapped_cell_coordinates(cells, *mappings: dict[str, int | None]) -> list[str]:
    mapped_columns = {
        index for mapping in mappings for index in mapping.values()
        if type(index) is int and index >= 0
    }
    return [
        cell.coordinate for index, cell in enumerate(cells)
        if index not in mapped_columns and _cell_value(cell.value) is not None
    ]


def _matched_header_roles(row: tuple, header_roles: dict[str, list[str]]) -> list[str]:
    values = [_cell_value(value) or "" for value in row]
    while values and not values[-1]:
        values.pop()
    signature = header_signature(values)
    matches = []
    for role, headers in header_roles.items():
        expected = list(headers)
        while expected and not expected[-1]:
            expected.pop()
        if header_signature(expected) == signature:
            matches.append(role)
    return matches


def _section_header_values(row: tuple) -> list[str]:
    values = [_cell_value(value) or "" for value in row]
    while values and not values[-1]:
        values.pop()
    return values


def _section_header_kind(headers: list[str]) -> str | None:
    candidates = _header_candidates(headers)
    core_fields = {field for field in ("quantity", "reported_unit_price_gross", "amount_gross") if field in candidates}
    context_fields = {
        field for field in ("document_date", "document_type", "document_reference", "counterparty", "contract")
        if field in candidates
    }
    if "item_name" in candidates:
        if len(core_fields) >= 2:
            return "single"
        if not core_fields:
            return "group"
        return "partial"
    if len(core_fields) >= 2 and context_fields:
        return "event"
    if core_fields or len(candidates) >= 3:
        return "partial"
    return None


def _unique_section_mapping(headers: list[str], row_number: int, role: str) -> dict[str, int | None]:
    ambiguities = _ambiguous_header_fields(headers)
    if ambiguities:
        fields = ", ".join(sorted(ambiguities))
        raise OneCImportError(
            f"Строка {row_number}: заголовки секции неоднозначны для полей {fields}."
        )
    mapping = _header_mapping(headers)
    columns: dict[int, list[str]] = {}
    for field, index in mapping.items():
        if index is not None:
            columns.setdefault(index, []).append(field)
    conflicts = [fields for fields in columns.values() if len(fields) > 1]
    if conflicts:
        fields = ", ".join(sorted({field for group in conflicts for field in group}))
        raise OneCImportError(
            f"Строка {row_number}: заголовки секции конфликтуют между полями {fields}."
        )
    if role == "group" and mapping.get("item_name") is None:
        raise OneCImportError(f"Строка {row_number}: в заголовках группы нет однозначного наименования.")
    if role == "event":
        core_count = sum(mapping.get(field) is not None for field in (
            "quantity", "reported_unit_price_gross", "amount_gross",
        ))
        context_count = sum(mapping.get(field) is not None for field in (
            "document_date", "document_type", "document_reference", "counterparty", "contract",
        ))
        if core_count < 2 or context_count < 1 or mapping.get("item_name") is not None:
            raise OneCImportError(f"Строка {row_number}: заголовки событий секции не подтверждены.")
    if role == "single":
        core_count = sum(mapping.get(field) is not None for field in (
            "quantity", "reported_unit_price_gross", "amount_gross",
        ))
        if mapping.get("item_name") is None or core_count < 2:
            raise OneCImportError(f"Строка {row_number}: заголовки новой таблицы не подтверждены.")
    return mapping


def _section_schema_signature(
    layout_type: str,
    group_header_signature: str | None,
    event_header_signature: str,
    *,
    two_level: bool,
) -> str:
    if layout_type != "hierarchical_grouped" or not two_level:
        return event_header_signature
    payload = json.dumps([group_header_signature, event_header_signature], separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _workbook_section(
    *,
    section_index: int,
    start_row: int,
    layout_type: str,
    group_headers: list[str],
    event_headers: list[str],
    group_mapping: dict[str, int | None],
    event_mapping: dict[str, int | None],
    two_level: bool,
    plan_region_id: str | None = None,
) -> _WorkbookSection:
    group_signature = header_signature(group_headers) if group_headers else None
    event_signature = header_signature(event_headers)
    signature = _section_schema_signature(
        layout_type, group_signature, event_signature, two_level=two_level,
    )
    return _WorkbookSection(
        section_index=section_index,
        section_id=f"section-{section_index:04d}-{signature[:12]}",
        start_row=start_row,
        layout_type=layout_type,
        signature=signature,
        group_headers=tuple(group_headers),
        event_headers=tuple(event_headers),
        group_header_signature=group_signature,
        event_header_signature=event_signature,
        group_mapping=dict(group_mapping),
        event_mapping=dict(event_mapping),
        two_level=two_level,
        plan_region_id=plan_region_id,
    )


def _explicit_total_label(value: object) -> bool:
    text = unicodedata.normalize("NFKC", _cell_value(value) or "").casefold()
    text = re.sub(r"[\s:;,.]+$", "", text).strip()
    if text in {"итог", "итого", "всего", "общий итог", "total", "grand total"}:
        return True
    return bool(re.fullmatch(r"(?:итого|всего)\s+(?:по|за)\s+[^\s].*", text))


def _nested_group_label(value: object) -> tuple[str, str] | None:
    """Return an explicit structural role and label from a marked group row."""
    text = _cell_value(value) or ""
    match = _NESTED_GROUP_LABEL_RE.fullmatch(text)
    if match is None:
        return None
    marker, label = match.groups()
    normalized = _header_key(marker)
    if normalized in {"раздел", "секция"}:
        role = "section"
    elif normalized in {"подраздел", "подгруппа"}:
        role = "subgroup"
    else:
        role = "nomenclature"
    return role, label.strip()


def _total_hierarchy_scope(value: object) -> str:
    """Choose only explicit subtotal scopes; generic totals close all context."""
    text = _header_key(value)
    if "раздел" in text or "секция" in text:
        return "section"
    if "подгрупп" in text or "подраздел" in text:
        return "subgroup"
    if "номенклатур" in text:
        return "nomenclature"
    return "all"


def _has_numeric_purchase_value(
    row: tuple,
    event_mapping: dict[str, int | None],
    group_mapping: dict[str, int | None],
) -> bool:
    group_identity_columns = {
        index for field in ("item_name", "item_code", "unit", "article", "manufacturer", "characteristic")
        if (index := group_mapping.get(field)) is not None
    }
    return any(
        (index := event_mapping.get(field)) is not None
        and index < len(row)
        and _cell_value(row[index]) is not None
        and (
            index not in group_identity_columns
            or (
                field == "reported_unit_price_gross"
                and index == group_mapping.get("item_name")
                and not _shared_group_label_is_text(row, group_mapping, event_mapping)
            )
        )
        for field in ("quantity", "reported_unit_price_gross", "amount_gross")
    )


def _row_has_event_evidence(
    row: tuple,
    group_mapping: dict[str, int | None],
    event_mapping: dict[str, int | None],
) -> bool:
    # In two-level TDSheets one physical column can mean a group label on a
    # group row and unit price on an event row. Text in that shared cell is
    # source-backed group evidence even when adjacent mapped quantity/amount
    # columns happen to be populated on the same row.
    if _shared_group_label_is_text(row, group_mapping, event_mapping):
        return False
    present_fields = [
        field for field in EVENT_FIELDS
        if (index := event_mapping.get(field)) is not None
        and index < len(row) and _cell_value(row[index]) is not None
    ]
    if not present_fields:
        return False
    # Numeric totals and similarly sparse rows have no purchase-event context.
    # Treat them as ambiguous instead of attaching them to the previous group.
    if not _has_event_context(row, group_mapping, event_mapping):
        return False
    group_identity_columns = {
        index for field in ("item_name", "item_code", "unit", "article", "manufacturer", "characteristic")
        if (index := group_mapping.get(field)) is not None
    }
    if any(event_mapping[field] not in group_identity_columns for field in present_fields):
        return True
    price_index = event_mapping.get("reported_unit_price_gross")
    if price_index is None or price_index >= len(row):
        return False
    value = row[price_index]
    return _is_numeric_price_value(value)


def _infer_layout(sheet, header_row: int, mapping: dict[str, int | None]) -> str:
    populated_names = 0
    detail_rows = 0
    name_index = mapping.get("item_name")
    if name_index is None:
        return "flat"
    for row in sheet.iter_rows(min_row=header_row + 1, max_row=min(header_row + 101, MAX_ROWS), values_only=True):
        if _has_mapped_value(row, mapping, EVENT_FIELDS):
            detail_rows += 1
            if name_index < len(row) and _cell_value(row[name_index]):
                populated_names += 1
    if detail_rows and populated_names / detail_rows < 0.65:
        return "hierarchical_grouped"
    return "flat"


def detect_workbook(path: Path) -> dict:
    workbook, normalized = _open_workbook(path)
    try:
        sheets = list(workbook.sheetnames)
        candidates = []
        too_wide_sheet_found = False
        for sheet_name in sheets:
            sheet = workbook[sheet_name]
            if (sheet.max_column or 0) > MAX_COLUMNS:
                too_wide_sheet_found = True
                continue
            try:
                structure = _detect_sheet_structure(sheet)
            except OneCImportError:
                continue
            score = sum(index is not None for index in structure["event_field_mapping"].values())
            score += sum(index is not None for index in structure["group_field_mapping"].values())
            candidates.append((sheet_name, structure, sheet, score))
        if not candidates:
            if too_wide_sheet_found:
                raise OneCImportError("В листе XLSX слишком много столбцов.")
            raise OneCImportError("В книге нет листа с заголовками для ручного сопоставления.")
        tdsheet = next((candidate for candidate in candidates if candidate[0].casefold() == "tdsheet"), None)
        recognized = [candidate for candidate in candidates if candidate[3] > 0]
        selected = tdsheet or (max(recognized, key=lambda candidate: candidate[3]) if recognized else candidates[0])
        sheet_name, structure, sheet, _score = selected
        if len(structure["headers"]) > MAX_COLUMNS or (sheet.max_column or 0) > MAX_COLUMNS:
            raise OneCImportError("В листе XLSX слишком много столбцов.")
        data_header_row = structure.get("event_header_row") or structure["header_row"]
        _check_data_row_limit(sheet, data_header_row + 1)
        return {
            "sheet_names": sheets,
            "sheet_name": sheet_name,
            **structure,
        }
    finally:
        workbook.close()
        if normalized:
            normalized.unlink(missing_ok=True)


def _decimal_within_limits(value: Decimal) -> bool:
    if not value.is_finite():
        return False
    parts = value.as_tuple()
    return (
        len(parts.digits) <= _MAX_DECIMAL_DIGITS
        and parts.exponent >= _MIN_DECIMAL_EXPONENT
        and abs(value.adjusted()) <= _MAX_DECIMAL_ADJUSTED
    )


def _numeric_lexeme(raw: str) -> tuple[str | None, str]:
    """Return a canonical decimal lexeme and an explicit parse status."""
    if "e" in raw.casefold():
        scientific = re.fullmatch(r"([0-9]+(?:[.,][0-9]+)?|[.,][0-9]+)[eE]([+-]?[0-9]+)", raw)
        if scientific is None:
            return None, "invalid"
        mantissa, exponent = scientific.groups()
        separator = "," if "," in mantissa else "." if "." in mantissa else None
        if separator:
            whole, fraction = mantissa.lstrip(".,").split(separator, 1) if mantissa[0] not in ".," else ("", mantissa[1:])
            if 1 <= len(whole) <= 3 and whole != "0" and len(fraction) == 3:
                return None, "ambiguous"
        return mantissa.replace(",", ".") + "E" + exponent, "valid"

    if " " in raw:
        if "," in raw and "." in raw:
            return None, "invalid"
        separator = "," if "," in raw else "." if "." in raw else None
        if separator:
            if raw.count(separator) != 1:
                return None, "invalid"
            integer, fraction = raw.rsplit(separator, 1)
            if not fraction.isascii() or not fraction.isdigit():
                return None, "invalid"
        else:
            integer, fraction = raw, ""
        groups = integer.split(" ")
        if (
            len(groups) < 2
            or not 1 <= len(groups[0]) <= 3
            or not groups[0].isascii()
            or not groups[0].isdigit()
            or not groups[0].strip("0")
            or any(not group.isascii() or not group.isdigit() or len(group) != 3 for group in groups[1:])
        ):
            return None, "invalid"
        whole = "".join(groups)
        return whole + ("." + fraction if separator else ""), "valid"

    if "," in raw and "." in raw:
        decimal_separator = "," if raw.rfind(",") > raw.rfind(".") else "."
        group_separator = "." if decimal_separator == "," else ","
        if raw.count(decimal_separator) != 1:
            return None, "invalid"
        integer, fraction = raw.rsplit(decimal_separator, 1)
        groups = integer.split(group_separator)
        if (
            not fraction.isascii()
            or not fraction.isdigit()
            or len(groups) < 2
            or not 1 <= len(groups[0]) <= 3
            or not groups[0].isascii()
            or not groups[0].isdigit()
            or not groups[0].strip("0")
            or any(not group.isascii() or not group.isdigit() or len(group) != 3 for group in groups[1:])
        ):
            return None, "invalid"
        return "".join(groups) + "." + fraction, "valid"

    separator = "," if "," in raw else "." if "." in raw else None
    if separator and raw.count(separator) > 1:
        groups = raw.split(separator)
        if (
            len(groups) < 2
            or not 1 <= len(groups[0]) <= 3
            or not groups[0].isascii()
            or not groups[0].isdigit()
            or not groups[0].strip("0")
            or any(not group.isascii() or not group.isdigit() or len(group) != 3 for group in groups[1:])
        ):
            return None, "invalid"
        return "".join(groups), "valid"

    if separator:
        integer, fraction = raw.split(separator, 1)
        if (integer and (not integer.isascii() or not integer.isdigit())) or (
            fraction and (not fraction.isascii() or not fraction.isdigit())
        ) or not fraction:
            return None, "invalid"
        if 1 <= len(integer) <= 3 and integer != "0" and len(fraction) == 3:
            return None, "ambiguous"
        return (integer or "0") + "." + fraction, "valid"

    if not raw.isascii() or not raw.isdigit():
        return None, "invalid"
    return raw, "valid"


def _parse_decimal_result(value: object) -> tuple[Decimal | None, str]:
    """Parse a numeric value without salvaging punctuation or text."""
    if value is None:
        return None, "missing"
    if isinstance(value, bool):
        return None, "invalid"
    if isinstance(value, Decimal) or isinstance(value, (int, float)):
        try:
            parsed = value if isinstance(value, Decimal) else Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return None, "invalid"
        return (parsed, "valid") if _decimal_within_limits(parsed) else (None, "invalid")

    raw = unicodedata.normalize("NFKC", str(value)).replace("−", "-").strip()
    if not raw:
        return None, "missing"
    if len(raw) > _MAX_NUMERIC_LEXEME_LENGTH:
        return None, "invalid"
    currency_suffix = _CURRENCY_SUFFIX_RE.search(raw)
    if currency_suffix is not None:
        raw = raw[:currency_suffix.start()].rstrip()
    if not raw:
        return None, "invalid"

    parenthesized_negative = raw.startswith("(") or raw.endswith(")")
    if parenthesized_negative:
        if not (raw.startswith("(") and raw.endswith(")")):
            return None, "invalid"
        raw = raw[1:-1].strip()
        if not raw or raw.startswith(("+", "-")):
            return None, "invalid"
        sign = "-"
    elif raw.startswith(("+", "-")):
        sign, raw = raw[0], raw[1:]
        if not raw:
            return None, "invalid"
    else:
        sign = ""

    raw = raw.replace("\u00a0", " ").replace("\u202f", " ")
    canonical, status = _numeric_lexeme(raw)
    if canonical is None:
        return None, status
    try:
        parsed = Decimal(sign + canonical)
    except (InvalidOperation, TypeError, ValueError):
        return None, "invalid"
    return (parsed, "valid") if _decimal_within_limits(parsed) else (None, "invalid")


def _parse_decimal(value: object) -> Decimal | None:
    return _parse_decimal_result(value)[0]


def normalize_currency_code(value: object) -> tuple[str | None, bool]:
    """Normalize only explicit, supported currency identifiers; never infer a default."""
    if value is None:
        return None, True
    if not isinstance(value, str):
        return None, False
    if len(value) > _CURRENCY_VALUE_MAX_LENGTH:
        return None, False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None, False
    normalized = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    if not normalized:
        return None, True
    alias_code = _CURRENCY_ALIASES.get(normalized)
    if alias_code:
        return alias_code, True
    code = normalized.upper()
    if code in _SUPPORTED_CURRENCY_CODES:
        return code, True
    return None, False


def _currency_source_cell_value(value: object) -> str | None:
    """Keep the exact cell text for currency provenance, including surrounding spaces."""
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def classify_source_currency(
    source_facts: dict[str, object] | object,
    optional_facts: dict[str, object] | object | None = None,
    *,
    organization_currency: str | None = None,
) -> dict[str, object]:
    """Classify source-backed currency evidence, then apply an optional organization default."""
    source = source_facts if isinstance(source_facts, dict) else {}
    optional = optional_facts if isinstance(optional_facts, dict) else {}
    if "currency_source_value" in source:
        event_raw = source.get("currency_source_value")
    elif source.get("currency") not in (None, ""):
        event_raw = source.get("currency")
    elif optional.get("currency") not in (None, ""):
        event_raw = optional.get("currency")
    else:
        event_raw = source.get("currency")
    if "group_currency_source_value" in source:
        group_raw = source.get("group_currency_source_value")
    else:
        group_raw = source.get("group_currency")

    evidence: list[tuple[str, str, str]] = []
    recognized: dict[str, str] = {}
    unknown_present = False
    for field, raw_value in (("currency", event_raw), ("group_currency", group_raw)):
        if raw_value is None or raw_value == "":
            continue
        raw = raw_value if isinstance(raw_value, str) else str(raw_value)
        code, valid = normalize_currency_code(raw_value)
        if valid and code is None:
            continue
        if not valid or code is None:
            unknown_present = True
            evidence.append((field, raw[:_CURRENCY_VALUE_MAX_LENGTH], ""))
            continue
        recognized[field] = code
        evidence.append((field, raw[:_CURRENCY_VALUE_MAX_LENGTH], code))

    suffix_codes: dict[str, str] = {}
    for field in ("reported_unit_price_gross", "amount_gross"):
        raw_value = source.get(f"{field}_source_value", source.get(field))
        if not isinstance(raw_value, str):
            continue
        bounded_raw = raw_value[:_CURRENCY_VALUE_MAX_LENGTH]
        if _CURRENCY_SUFFIX_RE.search(raw_value):
            suffix_codes[field] = "RUB"
            evidence.append((field, bounded_raw, "RUB"))

    distinct_codes = set(recognized.values()) | set(suffix_codes.values())
    basis = ""
    default_applied = False
    if len(distinct_codes) > 1:
        if recognized.get("currency") and recognized.get("group_currency") and recognized["currency"] != recognized["group_currency"]:
            basis = "group_event_currency_conflict"
        elif recognized.get("currency") and any(code != recognized["currency"] for code in suffix_codes.values()):
            basis = "currency_column_price_suffix_conflict"
        elif recognized.get("group_currency") and any(code != recognized["group_currency"] for code in suffix_codes.values()):
            basis = "group_currency_price_suffix_conflict"
        else:
            basis = "price_amount_currency_conflict"
        status, code = "conflict", ""
    elif unknown_present:
        status, code, basis = "uncertain", "", "unrecognized_currency_value"
    elif not distinct_codes:
        organization_code, organization_valid = normalize_currency_code(organization_currency)
        if organization_valid and organization_code:
            status, code, basis = "confirmed", organization_code, "company_default"
            default_applied = True
            evidence.append(("organization_setting", "", organization_code))
        else:
            status, code, basis = "missing", "", "no_currency_evidence"
    else:
        code = next(iter(distinct_codes))
        if recognized.get("currency") and recognized.get("group_currency"):
            basis = "event_group_currency_agreement"
        elif recognized.get("currency") and suffix_codes:
            basis = "currency_column_price_suffix_agreement"
        elif recognized.get("group_currency") and suffix_codes:
            basis = "group_currency_price_suffix_agreement"
        elif recognized.get("currency"):
            basis = "currency_column"
        elif recognized.get("group_currency"):
            basis = "group_currency_inherited"
        elif len(suffix_codes) > 1:
            basis = "price_amount_suffix_agreement"
        else:
            basis = "price_suffix"
        status = "confirmed"

    return {
        "status": status,
        "code": code,
        "basis": basis,
        "default_applied": default_applied,
        "source_value": event_raw if isinstance(event_raw, str) else (str(event_raw) if event_raw is not None else None),
        "group_source_value": group_raw if isinstance(group_raw, str) else (str(group_raw) if group_raw is not None else None),
        "evidence": tuple(evidence),
    }


def _currency_ledger_basis(
    source_facts: dict[str, object], organization_currency: str | None = None,
) -> dict[str, object]:
    currency = classify_source_currency(source_facts, organization_currency=organization_currency)
    return {
        "currency_status": currency["status"],
        "currency_code": currency["code"],
        "currency_basis": currency["basis"],
        "currency_default_applied": currency["default_applied"],
        "group_currency_source_value": currency["group_source_value"],
        "currency_evidence": [list(item) for item in currency["evidence"]],
    }


def _decimal_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in {"", "-0"} else text


def _date_value(value: object) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if value is None:
        return None
    text = str(value).strip()
    for pattern in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d", "%d/%m/%Y", "%Y.%m.%d"):
        try:
            return datetime.strptime(text, pattern).date().isoformat()
        except ValueError:
            pass
    return None


def _document_type_value(explicit_value: object | None, document_reference: str) -> str:
    explicit = _cell_value(explicit_value)
    if explicit:
        return explicit
    normalized = unicodedata.normalize("NFKC", document_reference).casefold().replace("ё", "е").strip()
    known_prefixes = (
        "поступление товаров и услуг",
        "авансовый отчет",
        "корректировка поступления",
        "возврат товаров поставщику",
        "возврат поставщику",
        "отмена поступления",
        "сторно поступления",
        "аннулирование поступления",
    )
    for prefix in known_prefixes:
        if normalized.startswith(prefix):
            return prefix[0].upper() + prefix[1:]
    return ""


def _operation_kind_from_document(value: object | None) -> str | None:
    normalized = unicodedata.normalize("NFKC", _cell_value(value) or "")
    normalized = normalized.casefold().replace("ё", "е").strip()
    non_receipt_kinds = set()
    if any(marker in normalized for marker in ("сторно", "сторнир", "отмен", "аннулир")):
        non_receipt_kinds.add("cancellation")
    if "возврат" in normalized:
        non_receipt_kinds.add("return")
    if len(non_receipt_kinds) > 1:
        return None
    if non_receipt_kinds:
        return next(iter(non_receipt_kinds))
    markers = (
        ("корректировка поступления", "adjustment"),
        ("поступление товаров и услуг", "receipt"),
        ("авансовый отчет", "advance_report"),
    )
    return next((kind for prefix, kind in markers if normalized.startswith(prefix)), None)


def _classify_purchase_operation(
    explicit_document_type: object | None,
    document_reference: str,
    *,
    quantity: Decimal | None,
    reported_price: Decimal | None,
    amount: Decimal | None,
) -> tuple[str, str, str]:
    """Classify only known source document labels; leave conflicting economics for review."""
    explicit_kind = _operation_kind_from_document(explicit_document_type)
    reference_kind = _operation_kind_from_document(document_reference)
    explicit_text = _cell_value(explicit_document_type)
    if explicit_text and explicit_kind is None and reference_kind is not None:
        return "unknown", "uncertain", "unrecognized_explicit_document_type"
    if explicit_kind and reference_kind and explicit_kind != reference_kind:
        return "unknown", "uncertain", "document_type_reference_conflict"

    kind = explicit_kind or reference_kind
    if kind is None:
        return "unknown", "uncertain", "unrecognized_document_operation"
    if explicit_kind and reference_kind:
        document_basis = "document_type_and_reference_agree"
    elif explicit_kind:
        document_basis = "explicit_document_type"
    else:
        document_basis = "document_reference"

    if kind in {"receipt", "advance_report"}:
        if any(value is not None and value < 0 for value in (quantity, reported_price, amount)):
            return "unknown", "uncertain", "purchase_document_negative_financial_sign"
        return kind, "confirmed", document_basis
    if kind == "return":
        economic_signs = [value for value in (quantity, amount) if value is not None]
        if any(value > 0 for value in economic_signs) and any(value < 0 for value in economic_signs):
            return "unknown", "uncertain", "return_quantity_amount_sign_conflict"
        if not any(value < 0 for value in economic_signs):
            return "unknown", "uncertain", "return_without_negative_quantity_or_amount"
        if reported_price is not None and reported_price < 0:
            return "unknown", "uncertain", "return_reported_price_sign_conflict"
        return "return", "confirmed", "return_document_and_negative_source_value"
    if kind == "adjustment":
        return "adjustment", "review_required", "recognized_correction_price_impact_unresolved"
    if kind == "cancellation":
        return "cancellation", "confirmed", document_basis
    return "unknown", "uncertain", "unrecognized_document_operation"


def _mapped(row: tuple, mapping: dict[str, int | None], field: str) -> object | None:
    index = mapping.get(field)
    return row[index] if index is not None and index < len(row) else None


def _warehouse_value(row: tuple, mapping: dict[str, int | None]) -> str | None:
    """Accept only a bounded text value from this physical event row."""
    value = _mapped(row, mapping, "warehouse")
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 32_767:
        return None
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return text


def _split_name_unit(name: str, raw_unit: str, strategy: str) -> tuple[str, str]:
    if raw_unit:
        if raw_unit != name and normalize_unit_family(raw_unit):
            return name, raw_unit
        if normalize_unit_family(raw_unit):
            return name, raw_unit
    if strategy in {"comma_suffix_unit", "comma_or_parentheses"} and "," in name:
        base, suffix = name.rsplit(",", 1)
        suffix = suffix.strip()
        if base.strip() and suffix and normalize_unit_family(suffix):
            return base.strip(), suffix
    if strategy == "comma_or_parentheses":
        match = re.match(r"^(.*?)[(]\s*([^()]+?)\s*[)]$", name)
        if match and normalize_unit_family(match.group(2)):
            return match.group(1).strip(), match.group(2).strip()
    return name.strip(), raw_unit


def _unit_values_conflict(group_unit: str, event_unit: str) -> bool:
    if not group_unit or not event_unit:
        return False
    group_family = normalize_unit_family(group_unit)
    event_family = normalize_unit_family(event_unit)
    if group_family and event_family:
        return group_family != event_family
    return _header_key(group_unit) != _header_key(event_unit)


def parse_workbook(
    path: Path,
    *,
    filename: str,
    file_sha256: str,
    sheet_name: str,
    header_row: int,
    headers: list[str],
    layout_type: str,
    field_mapping: dict[str, int | None],
    item_name_parse_strategy: str,
    group_header_row: int | None = None,
    event_header_row: int | None = None,
    group_headers: list[str] | None = None,
    group_field_mapping: dict[str, int | None] | None = None,
    event_field_mapping: dict[str, int | None] | None = None,
    group_header_signature: str | None = None,
    event_header_signature: str | None = None,
    structure_plan_sections: list[dict[str, object]] | None = None,
    structure_plan_sha256: str | None = None,
    organization_currency: str | None = None,
) -> ParsedWorkbook:
    if layout_type not in {"hierarchical_grouped", "flat"}:
        raise OneCImportError("Неизвестный тип структуры отчёта.")
    planned_sections = structure_plan_sections or None
    if planned_sections is not None:
        if (
            not re.fullmatch(r"[a-f0-9]{64}", structure_plan_sha256 or "")
            or not 1 <= len(planned_sections) <= 16
        ):
            raise OneCImportError("План структуры не прошёл внутреннюю проверку.")
        first_plan_section = planned_sections[0]
        if first_plan_section.get("layout_type") != layout_type:
            raise OneCImportError("Тип структуры плана не совпадает с подтверждённой схемой.")
        headers = list(first_plan_section.get("event_headers", []))
        group_headers = list(first_plan_section.get("group_headers", []))
        field_mapping = dict(first_plan_section.get("event_field_mapping", {}))
        event_field_mapping = dict(first_plan_section.get("event_field_mapping", {}))
        group_field_mapping = dict(first_plan_section.get("group_field_mapping", {}))
        event_rows = list(first_plan_section.get("event_header_rows", []))
        group_rows = list(first_plan_section.get("group_header_rows", []))
        if not event_rows or event_rows != sorted(set(event_rows)):
            raise OneCImportError("План содержит некорректные координаты заголовков.")
        header_row = event_rows[-1]
        event_header_row = event_rows[-1]
        group_header_row = group_rows[-1] if group_rows else None
    if not headers or len(headers) > MAX_COLUMNS:
        raise OneCImportError("В XLSX нет допустимых заголовков.")
    event_mapping = {
        key: (event_field_mapping or field_mapping).get(key)
        for key in FIELD_NAMES
    }
    group_mapping = {
        key: (group_field_mapping or field_mapping).get(key)
        for key in FIELD_NAMES
    } if layout_type == "hierarchical_grouped" else {key: None for key in FIELD_NAMES}
    if layout_type == "hierarchical_grouped":
        # Warehouses belong to event rows only, even when a one-row header is
        # used for a grouped report.
        group_mapping["warehouse"] = None
    group_header_row = group_header_row or (header_row if layout_type == "hierarchical_grouped" else None)
    event_header_row = event_header_row or header_row
    group_headers = group_headers or (headers if layout_type == "hierarchical_grouped" else [])
    if any(index is not None and index >= len(headers) for index in event_mapping.values()):
        raise OneCImportError("Сопоставление содержит столбец вне заголовков.")
    if layout_type == "hierarchical_grouped" and any(
        index is not None and index >= len(group_headers) for index in group_mapping.values()
    ):
        raise OneCImportError("Сопоставление полей группы содержит столбец вне заголовков.")
    if (group_mapping if layout_type == "hierarchical_grouped" else event_mapping).get("item_name") is None:
        raise OneCImportError("Сопоставьте поле «Наименование номенклатуры».")
    if not any(event_mapping.get(name) is not None for name in ("quantity", "reported_unit_price_gross", "amount_gross")):
        raise OneCImportError("Сопоставьте хотя бы одно поле: количество, цена или сумма.")
    initial_event_mapping = dict(event_mapping)
    initial_group_mapping = dict(group_mapping)

    workbook, normalized = _open_workbook(path)
    try:
        if sheet_name not in workbook.sheetnames:
            raise OneCImportError("Выбранный лист отсутствует в книге.")
        sheet = workbook[sheet_name]
        if (sheet.max_column or 0) > MAX_COLUMNS or len(headers) > MAX_COLUMNS:
            raise OneCImportError("В листе XLSX слишком много столбцов.")
        first_data_row = event_header_row + 1
        _check_data_row_limit(sheet, first_data_row)
        physical_row_count = max(sheet.max_row or 0, event_header_row)

        row_ledger: list[ParsedSourceRow] = []
        selected_header_roles: dict[int, list[str]] = {}
        if planned_sections is not None:
            for row_number in planned_sections[0].get("group_header_rows", []):
                selected_header_roles.setdefault(int(row_number), []).append("group_header")
            for row_number in planned_sections[0].get("event_header_rows", []):
                selected_header_roles.setdefault(int(row_number), []).append("event_header")
        else:
            if group_header_row is not None:
                selected_header_roles.setdefault(group_header_row, []).append("group_header")
            selected_header_roles.setdefault(event_header_row, []).append("event_header")
        two_level_sections = bool(
            layout_type == "hierarchical_grouped"
            and group_header_row != event_header_row
        )
        initial_section_start = min(
            row for row in (group_header_row, event_header_row) if row is not None
        )
        initial_group_signature = (
            group_header_signature or header_signature(group_headers)
            if layout_type == "hierarchical_grouped" else None
        )
        initial_event_signature = event_header_signature or header_signature(headers)
        initial_section = _workbook_section(
            section_index=1,
            start_row=initial_section_start,
            layout_type=layout_type,
            group_headers=group_headers,
            event_headers=headers,
            group_mapping=group_mapping,
            event_mapping=event_mapping,
            two_level=two_level_sections,
            plan_region_id=(str(first_plan_section.get("region_id")) if planned_sections is not None else None),
        )
        # Profiles can resolve repeated headings in the selected section. Such
        # an exact schema may be reused, but a new schema must be unambiguous.
        known_single_sections: dict[str, _WorkbookSection] = {}
        known_group_mappings: dict[str, dict[str, int | None]] = {}
        known_event_mappings: dict[str, dict[str, int | None]] = {}
        known_pair_sections: dict[str, _WorkbookSection] = {}
        if two_level_sections:
            known_group_mappings[initial_section.group_header_signature or ""] = dict(group_mapping)
            known_event_mappings[initial_section.event_header_signature] = dict(event_mapping)
            known_pair_sections[initial_section.signature] = initial_section
        else:
            known_single_sections[initial_section.event_header_signature] = initial_section
        section_history = [initial_section]
        active_section = initial_section
        planned_header_rows: dict[int, dict[str, object]] = {}
        planned_section_templates: dict[int, _WorkbookSection] = {}
        if planned_sections is not None:
            for planned_index, planned in enumerate(planned_sections[1:], start=2):
                planned_group_headers = list(planned.get("group_headers", []))
                planned_event_headers = list(planned.get("event_headers", []))
                planned_group_mapping = dict(planned.get("group_field_mapping", {}))
                planned_event_mapping = dict(planned.get("event_field_mapping", {}))
                planned_group_rows = [int(value) for value in planned.get("group_header_rows", [])]
                planned_event_rows = [int(value) for value in planned.get("event_header_rows", [])]
                if (
                    planned.get("layout_type") not in {"flat", "hierarchical_grouped"}
                    or not planned_event_rows
                    or planned_event_rows != sorted(set(planned_event_rows))
                    or planned_group_rows != sorted(set(planned_group_rows))
                ):
                    raise OneCImportError("План содержит несовместимые или повторяющиеся секции.")
                section_two_level = bool(
                    planned.get("layout_type") == "hierarchical_grouped"
                    and planned_group_rows
                    and planned_group_rows[-1] != planned_event_rows[-1]
                )
                section_template = _workbook_section(
                    section_index=planned_index,
                    start_row=int(planned.get("start_row", min(planned_event_rows))),
                    layout_type=str(planned.get("layout_type")),
                    group_headers=planned_group_headers,
                    event_headers=planned_event_headers,
                    group_mapping=planned_group_mapping,
                    event_mapping=planned_event_mapping,
                    two_level=section_two_level,
                    plan_region_id=str(planned.get("region_id", "")),
                )
                planned_section_templates[planned_index] = section_template
                for header_row_number in sorted(set(planned_group_rows + planned_event_rows)):
                    planned_header_rows[header_row_number] = {
                        "section_index": planned_index,
                        "section_start": int(planned.get("start_row", min(planned_event_rows))),
                        "roles": [
                            role for role, rows in (
                                ("group_header", planned_group_rows),
                                ("event_header", planned_event_rows),
                            ) if header_row_number in rows
                        ],
                    }

        def add_row_ledger(
            ledger_sheet_name: str,
            ledger_row_number: int,
            ledger_cells,
            *,
            role: str,
            status: str,
            classification_basis: dict[str, object],
            group_number: int | None = None,
            group_id: str | None = None,
            event_id: str | None = None,
            section: _WorkbookSection | None = None,
            preamble: bool = False,
        ) -> ParsedSourceRow:
            section = section or active_section
            basis = dict(classification_basis)
            basis.update({
                "section_id": "preamble" if preamble else section.section_id,
                "section_index": 0 if preamble else section.section_index,
                "section_schema_sha256": None if preamble else section.signature,
            })
            if section.plan_region_id and structure_plan_sha256:
                basis["plan_region_id"] = section.plan_region_id
                basis["structure_plan_sha256"] = structure_plan_sha256
            return _source_row_ledger_entry(
                ledger_sheet_name, ledger_row_number, ledger_cells,
                role=role,
                status=status,
                classification_basis=basis,
                group_number=group_number,
                group_id=group_id,
                event_id=event_id,
            )

        for row_number, cells in enumerate(
            sheet.iter_rows(min_row=1, max_row=event_header_row, values_only=False), start=1,
        ):
            if not _row_has_source_content(cells):
                continue
            roles = selected_header_roles.get(row_number)
            planned_preamble = planned_sections is not None and not roles
            row_ledger.append(add_row_ledger(
                sheet_name, row_number, cells,
                role="header" if roles else "uncertain" if planned_preamble else "preamble",
                status="interpreted" if roles else "uncertain" if planned_preamble else "ignored",
                classification_basis={
                    "rule": (
                        "selected_header_row" if roles
                        else "single_cell_preamble_requires_human_review" if planned_preamble
                        else "outside_selected_header_rows"
                    ),
                    "roles": roles or [],
                },
                section=initial_section,
                preamble=not bool(roles),
            ))

        events: list[ParsedEvent] = []
        current_item: _GroupContext | None = None
        hierarchy_context: list[_HierarchyNode] = []

        def clear_group_context() -> None:
            nonlocal current_item
            current_item = None
            hierarchy_context.clear()

        item_keys: set[str] = set()
        labels_by_group: Counter[tuple[str, str]] = Counter()
        normalized_labels_by_group: Counter[tuple[str, str]] = Counter()
        codes_by_key: dict[str, dict[str, str | None]] = {}
        unit_values: set[str] = set()
        identity_issues: list[dict] = []
        type_counts: Counter[str] = Counter()
        event_dates: list[str] = []
        invalid_numeric_event_count = 0
        operation_review_rows: list[int] = []
        currency_review_count = 0
        currency_review_rows: list[int] = []
        tax_basis_review_count = 0
        tax_basis_review_rows: list[int] = []
        unit_conflict_count = 0
        unit_conflict_rows: list[int] = []
        group_count = 0
        observed_rows = 0
        skipped_row_count = 0
        pending_group_header: dict | None = None

        for row_number, cells in enumerate(
            sheet.iter_rows(min_row=first_data_row, values_only=False), start=first_data_row
        ):
            observed_rows += 1
            physical_row_count = max(physical_row_count, row_number)
            if observed_rows > MAX_ROWS:
                raise OneCImportError(TOO_MANY_ROWS_MESSAGE)
            row = tuple(cell.value for cell in cells)
            if any(cell.data_type == "f" for cell in cells):
                raise OneCImportError("Формулы в исходном отчёте не поддерживаются. Сохраните значения без формул.")

            has_source_content = any(_cell_value(value) is not None for value in row)
            planned_header = planned_header_rows.get(row_number)
            if planned_header is not None:
                if not has_source_content:
                    raise OneCImportError(
                        f"Строка {row_number}: подтверждённая полоса заголовка пуста в исходном XLSX."
                    )
                if row_number == planned_header["section_start"]:
                    planned_index = int(planned_header["section_index"])
                    active_section = planned_section_templates[planned_index]
                    layout_type = active_section.layout_type
                    two_level_sections = active_section.two_level
                    section_history.append(active_section)
                    group_mapping = dict(active_section.group_mapping)
                    event_mapping = dict(active_section.event_mapping)
                    clear_group_context()
                roles = list(planned_header["roles"])
                row_ledger.append(add_row_ledger(
                    sheet_name, row_number, cells,
                    role="header", status="ignored",
                    classification_basis={
                        "rule": "confirmed_interpretation_plan_header_band",
                        "header_roles": roles,
                        "region_id": active_section.plan_region_id,
                        "plan_sha256": structure_plan_sha256,
                    },
                ))
                continue

            if pending_group_header is not None:
                if not has_source_content:
                    raise OneCImportError(
                        f"Строка {pending_group_header['row_number']}: заголовок группы секции не подтверждён заголовком событий."
                    )
                event_headers_for_section = _section_header_values(row)
                event_signature_for_section = header_signature(event_headers_for_section)
                event_kind = _section_header_kind(event_headers_for_section)
                if event_signature_for_section in known_event_mappings:
                    section_event_mapping = dict(known_event_mappings[event_signature_for_section])
                elif event_kind == "event":
                    section_event_mapping = _unique_section_mapping(
                        event_headers_for_section, row_number, "event",
                    )
                else:
                    raise OneCImportError(
                        f"Строка {row_number}: заголовок событий новой секции отсутствует, неизвестен или неоднозначен."
                    )

                pair_signature = _section_schema_signature(
                    layout_type,
                    pending_group_header["signature"],
                    event_signature_for_section,
                    two_level=True,
                )
                known_pair = known_pair_sections.get(pair_signature)
                section_group_headers = pending_group_header["headers"]
                section_event_headers = event_headers_for_section
                section_group_mapping = dict(pending_group_header["mapping"])
                if known_pair is not None:
                    section_group_headers = list(known_pair.group_headers)
                    section_event_headers = list(known_pair.event_headers)
                    section_group_mapping = dict(known_pair.group_mapping)
                    section_event_mapping = dict(known_pair.event_mapping)
                active_section = _workbook_section(
                    section_index=len(section_history) + 1,
                    start_row=pending_group_header["row_number"],
                    layout_type=layout_type,
                    group_headers=section_group_headers,
                    event_headers=section_event_headers,
                    group_mapping=section_group_mapping,
                    event_mapping=section_event_mapping,
                    two_level=True,
                )
                section_history.append(active_section)
                known_group_mappings.setdefault(
                    active_section.group_header_signature or "",
                    dict(active_section.group_mapping),
                )
                known_event_mappings.setdefault(
                    active_section.event_header_signature,
                    dict(active_section.event_mapping),
                )
                known_pair_sections.setdefault(active_section.signature, active_section)
                group_mapping = dict(active_section.group_mapping)
                event_mapping = dict(active_section.event_mapping)
                clear_group_context()
                row_ledger.append(add_row_ledger(
                    sheet_name, pending_group_header["row_number"], pending_group_header["cells"],
                    role="header", status="ignored",
                    classification_basis={
                        "rule": "confirmed_section_header_pair",
                        "header_role": "group_header",
                        "header_signature": active_section.group_header_signature,
                    },
                ))
                row_ledger.append(add_row_ledger(
                    sheet_name, row_number, cells,
                    role="header", status="ignored",
                    classification_basis={
                        "rule": "confirmed_section_header_pair",
                        "header_role": "event_header",
                        "header_signature": active_section.event_header_signature,
                    },
                ))
                pending_group_header = None
                continue

            if not has_source_content:
                continue

            section_headers = _section_header_values(row)
            section_header_signature = header_signature(section_headers)
            section_header_kind = _section_header_kind(section_headers)
            if planned_sections is not None:
                if section_header_kind is not None:
                    raise OneCImportError(
                        f"Строка {row_number}: обнаружен неподтверждённый заголовок или граница секции вне плана."
                    )
            elif two_level_sections:
                known_group_mapping = known_group_mappings.get(section_header_signature)
                if known_group_mapping is not None or section_header_kind == "group":
                    section_group_mapping = (
                        dict(known_group_mapping)
                        if known_group_mapping is not None
                        else _unique_section_mapping(section_headers, row_number, "group")
                    )
                    pending_group_header = {
                        "row_number": row_number,
                        "cells": tuple(cells),
                        "headers": section_headers,
                        "signature": section_header_signature,
                        "mapping": section_group_mapping,
                    }
                    clear_group_context()
                    continue

                known_event_mapping = known_event_mappings.get(section_header_signature)
                if section_header_signature == active_section.event_header_signature:
                    clear_group_context()
                    row_ledger.append(add_row_ledger(
                        sheet_name, row_number, cells,
                        role="header", status="ignored",
                        classification_basis={
                            "rule": "repeated_event_header_without_group_boundary",
                            "header_role": "event_header",
                            "header_signature": section_header_signature,
                        },
                    ))
                    continue
                if known_event_mapping is not None or section_header_kind == "event":
                    raise OneCImportError(
                        f"Строка {row_number}: новый заголовок событий секции не подтверждён заголовком группы."
                    )
                if section_header_kind in {"single", "partial"}:
                    raise OneCImportError(
                        f"Строка {row_number}: заголовки секции неизвестны или несовместимы с двухуровневой структурой."
                    )
            else:
                known_single = known_single_sections.get(section_header_signature)
                if known_single is not None:
                    section_group_headers = list(known_single.group_headers)
                    section_event_headers = list(known_single.event_headers)
                    section_group_mapping = dict(known_single.group_mapping)
                    section_event_mapping = dict(known_single.event_mapping)
                elif section_header_kind == "single":
                    section_event_mapping = _unique_section_mapping(
                        section_headers, row_number, "single",
                    )
                    section_event_headers = section_headers
                    if layout_type == "hierarchical_grouped":
                        section_group_headers = section_headers
                        section_group_mapping = dict(section_event_mapping)
                        section_group_mapping["warehouse"] = None
                    else:
                        section_group_headers = []
                        section_group_mapping = {key: None for key in FIELD_NAMES}
                else:
                    if section_header_kind in {"event", "partial"}:
                        raise OneCImportError(
                            f"Строка {row_number}: заголовки секции неизвестны, неполны или неоднозначны."
                        )
                    section_event_headers = []
                    section_group_headers = []
                    section_event_mapping = {}
                    section_group_mapping = {}

                if known_single is not None or section_header_kind == "single":
                    if known_single is not None:
                        # An exact prior schema may reuse its confirmed mapping.
                        pass
                    section_template = _workbook_section(
                        section_index=len(section_history) + 1,
                        start_row=row_number,
                        layout_type=layout_type,
                        group_headers=section_group_headers,
                        event_headers=section_event_headers,
                        group_mapping=section_group_mapping,
                        event_mapping=section_event_mapping,
                        two_level=False,
                    )
                    active_section = section_template
                    section_history.append(active_section)
                    known_single_sections.setdefault(
                        active_section.event_header_signature, active_section,
                    )
                    group_mapping = dict(active_section.group_mapping)
                    event_mapping = dict(active_section.event_mapping)
                    clear_group_context()
                    row_ledger.append(add_row_ledger(
                        sheet_name, row_number, cells,
                        role="header", status="ignored",
                        classification_basis={
                            "rule": "confirmed_section_header",
                            "header_role": "table_header",
                            "header_signature": active_section.event_header_signature,
                        },
                    ))
                    continue

            total_mapping = group_mapping if layout_type == "hierarchical_grouped" else event_mapping
            total_label = _mapped(row, total_mapping, "item_name")
            if _explicit_total_label(total_label):
                if _has_event_context(row, group_mapping, event_mapping):
                    raise OneCImportError(
                        f"Строка {row_number}: метка итога конфликтует с контекстом события закупки."
                    )
                current_item = None
                total_scope = _total_hierarchy_scope(total_label)
                if layout_type == "hierarchical_grouped":
                    if total_scope == "subgroup":
                        hierarchy_context[:] = [node for node in hierarchy_context if node.role == "section"]
                    elif total_scope != "nomenclature":
                        hierarchy_context.clear()
                skipped_row_count += 1
                row_ledger.append(add_row_ledger(
                    sheet_name, row_number, cells,
                    role="total", status="ignored",
                    classification_basis={
                        "rule": "explicit_total_label_without_event_context",
                        "label_field": "item_name",
                        "closes_hierarchy_scope": total_scope,
                        "remaining_parent_group_ids": [node.group_id for node in hierarchy_context],
                    },
                ))
                continue

            unit_conflict = False
            row_group_id: str | None = None
            event_group_path: list[dict[str, object]] = []
            if layout_type == "hierarchical_grouped":
                # In grouped reports, group and event headers have independent
                # meanings. In particular, the same physical column can hold
                # an item label on a group row and a price on event rows.
                shared_text_group = _shared_group_label_is_text(row, group_mapping, event_mapping)
                if shared_text_group and (
                    _has_event_context(row, group_mapping, event_mapping)
                    or _has_numeric_purchase_value(row, event_mapping, group_mapping)
                ):
                    raise OneCImportError(
                        f"Строка {row_number}: текст в общей колонке названия/цены конфликтует с признаками события закупки."
                    )
                event_present = _row_has_event_evidence(row, group_mapping, event_mapping)
                if not event_present:
                    if _has_numeric_purchase_value(row, event_mapping, group_mapping):
                        # Refuse ambiguous totals or sparse purchases here. A
                        # warning could be hidden by the bounded preview list.
                        raise OneCImportError(
                            f"Строка {row_number}: числовые поля похожи на событие закупки, но его роль не подтверждена."
                        )
                    raw_group_name = _cell_value(_mapped(row, group_mapping, "item_name")) or ""
                    raw_group_code = _cell_value(_mapped(row, group_mapping, "item_code"))
                    if raw_group_code and re.fullmatch(r"[-+]?\d+\.0+", raw_group_code):
                        raw_group_code = raw_group_code.split(".", 1)[0]
                    marked_group = _nested_group_label(raw_group_name)
                    if marked_group is not None and marked_group[0] in {"section", "subgroup"}:
                        if _has_event_context(row, group_mapping, event_mapping):
                            raise OneCImportError(
                                f"Строка {row_number}: структурная группа конфликтует с реквизитами события закупки."
                            )
                        hierarchy_role, hierarchy_label = marked_group
                        hierarchy_depth = 0 if hierarchy_role == "section" else 1
                        parents = [node for node in hierarchy_context if node.depth < hierarchy_depth]
                        hierarchy_context[:] = parents
                        group_count += 1
                        hierarchy_group_id = source_group_id(file_sha256, sheet_name, group_count)
                        node = _HierarchyNode(
                            group_number=group_count,
                            group_id=hierarchy_group_id,
                            source_row=row_number,
                            label=hierarchy_label,
                            role=hierarchy_role,
                            depth=hierarchy_depth,
                        )
                        hierarchy_context.append(node)
                        current_item = None
                        row_ledger.append(add_row_ledger(
                            sheet_name, row_number, cells,
                            role="group", status="interpreted",
                            classification_basis={
                                "rule": "explicit_nested_group_label",
                                "hierarchy_role": hierarchy_role,
                                "hierarchy_depth": hierarchy_depth,
                                "group_path": [parent.to_dict() for parent in (*parents, node)],
                            },
                            group_number=group_count,
                            group_id=hierarchy_group_id,
                        ))
                        continue

                    item_label = marked_group[1] if marked_group and marked_group[0] == "nomenclature" else raw_group_name
                    shared_name_price_cell = (
                        group_mapping.get("item_name") is not None
                        and group_mapping.get("item_name") == event_mapping.get("reported_unit_price_gross")
                    )
                    numeric_shared_label = (
                        shared_name_price_cell
                        and _is_numeric_price_value(item_label)
                    )
                    raw_group_unit = _cell_value(_mapped(row, group_mapping, "unit")) or ""
                    name, unit = _split_name_unit(item_label, raw_group_unit, item_name_parse_strategy)
                    group_optional = {
                        field: _cell_value(_mapped(row, group_mapping, field))
                        for field in ("article", "manufacturer", "characteristic", "supplier_code", "supplier_inn", "vat_rate", "currency", "organization")
                    }
                    mapped_identity = bool(
                        raw_group_code
                        or unit
                        or marked_group and marked_group[0] == "nomenclature"
                        or any(
                            group_optional.get(field)
                            for field in ("article", "manufacturer", "characteristic")
                        )
                    )
                    # A legacy grouped section labels this column as
                    # nomenclature. Keep its established text-only item rows
                    # when no explicit nested hierarchy is active. Once a
                    # section/subgroup marker is present, bare text is
                    # ambiguous and cannot replace the proven item identity.
                    has_item_identity = bool(raw_group_name or raw_group_code) and bool(
                        mapped_identity or (raw_group_name and not hierarchy_context)
                    )
                    if has_item_identity and not (numeric_shared_label and not raw_group_code):
                        group_count += 1
                        if unit:
                            unit_values.add(unit)
                        if not raw_group_code:
                            if name:
                                labels_by_group[(_display_repeat_key(name), _display_repeat_key(unit))] += 1
                                normalized_labels_by_group[(_header_key(name), _header_key(unit))] += 1
                        group_source = {
                            f"group_{field}": _cell_value(_mapped(row, group_mapping, field))
                            for field in FIELD_NAMES if field != "warehouse" and group_mapping.get(field) is not None
                        }
                        group_source["group_currency_source_value"] = _currency_source_cell_value(
                            _mapped(row, group_mapping, "currency")
                        )
                        group_id = source_group_id(file_sha256, sheet_name, group_count)
                        item_depth = max((node.depth for node in hierarchy_context), default=-1) + 1
                        group_path = tuple(hierarchy_context)
                        current_item = _GroupContext(
                            item_code=raw_group_code,
                            item_name=name,
                            raw_unit=unit,
                            group_number=group_count,
                            raw_label=raw_group_name,
                            optional_facts=group_optional,
                            source_facts=group_source,
                            parent_path=group_path,
                            hierarchy_depth=item_depth,
                            source_row=row_number,
                        )
                        row_group_id = group_id
                        item_node = _HierarchyNode(
                            group_number=group_count,
                            group_id=group_id,
                            source_row=row_number,
                            label=name,
                            role="nomenclature",
                            depth=item_depth,
                        )
                        row_ledger.append(add_row_ledger(
                            sheet_name, row_number, cells,
                            role="group", status="interpreted",
                            classification_basis={
                                "rule": "confirmed_nomenclature_group",
                                "fields_present": _present_mapped_fields(row, group_mapping, FIELD_NAMES),
                                "identity_evidence": (
                                    "explicit_nomenclature_marker"
                                    if marked_group and marked_group[0] == "nomenclature"
                                    else "mapped_identity_fields" if mapped_identity
                                    else "legacy_nomenclature_column_without_nested_context"
                                ),
                                "hierarchy_role": "nomenclature",
                                "hierarchy_depth": item_depth,
                                "group_path": [parent.to_dict() for parent in (*group_path, item_node)],
                                **_currency_ledger_basis(group_source, organization_currency),
                            },
                            group_number=group_count,
                            group_id=row_group_id,
                        ))
                    else:
                        clear_group_context()
                        skipped_row_count += 1
                        group_signals = _present_mapped_fields(row, group_mapping, FIELD_NAMES)
                        event_signals = _present_mapped_fields(row, event_mapping, EVENT_FIELDS)
                        unmapped_coordinates = _unmapped_cell_coordinates(
                            cells, group_mapping, event_mapping,
                        )
                        uncertain = bool(group_signals or event_signals or unmapped_coordinates)
                        row_ledger.append(add_row_ledger(
                            sheet_name, row_number, cells,
                            role="uncertain" if uncertain else "skipped",
                            status="uncertain" if uncertain else "ignored",
                            classification_basis={
                                "rule": "unconfirmed_group_role_or_identity",
                                "group_fields_present": group_signals,
                                "event_fields_present": event_signals,
                                "unmapped_cell_coordinates": unmapped_coordinates,
                                "raw_group_label_present": bool(raw_group_name),
                                "numeric_shared_label": numeric_shared_label,
                            },
                        ))
                    continue

                if current_item is None or not (current_item.item_name or current_item.item_code):
                    raise OneCImportError(
                        f"Строка {row_number}: найдено событие закупки без предшествующей группы номенклатуры."
                    )
                raw_event_code = _cell_value(_mapped(row, event_mapping, "item_code"))
                if raw_event_code and re.fullmatch(r"[-+]?\d+\.0+", raw_event_code):
                    raw_event_code = raw_event_code.split(".", 1)[0]
                if current_item.item_code and raw_event_code and current_item.item_code != raw_event_code:
                    identity_issues.append({"code": "group_event_code_conflict", "source_row": row_number})
                # Item identity comes only from the group row. An event-row
                # code is retained below as source provenance, never promoted
                # into a new canonical item identity.
                code = current_item.item_code or None
                name = current_item.item_name
                event_unit = _cell_value(_mapped(row, event_mapping, "unit")) or ""
                unit_conflict = _unit_values_conflict(current_item.raw_unit, event_unit)
                unit = event_unit if unit_conflict else current_item.raw_unit or event_unit
                group_num: int | None = current_item.group_number
                raw_group_label = current_item.raw_label
                row_group_id = source_group_id(file_sha256, sheet_name, group_num)
                item_node = _HierarchyNode(
                    group_number=current_item.group_number,
                    group_id=row_group_id,
                    source_row=current_item.source_row,
                    label=current_item.item_name,
                    role="nomenclature",
                    depth=current_item.hierarchy_depth,
                )
                event_group_path = [
                    node.to_dict() for node in (*current_item.parent_path, item_node)
                ]
                row_optional = {
                    field: _cell_value(_mapped(row, event_mapping, field))
                    for field in ("article", "manufacturer", "characteristic", "supplier_code", "supplier_inn", "vat_rate", "currency", "organization", "document_stable_reference", "document_line_number")
                }
                row_optional["warehouse"] = _warehouse_value(row, event_mapping)
                optional = {
                    field: (
                        row_optional.get(field)
                        if field in {"document_stable_reference", "document_line_number"}
                        else row_optional.get(field) or current_item.optional_facts.get(field)
                    )
                    for field in row_optional
                }
                source_facts = dict(current_item.source_facts)
                source_facts.update({
                    field: _cell_value(_mapped(row, event_mapping, field))
                    for field in FIELD_NAMES if event_mapping.get(field) is not None
                })
                for field in ("document_stable_reference", "document_line_number"):
                    source_facts[field] = _cell_value(_mapped(row, event_mapping, field))
                source_facts["group_unit"] = current_item.raw_unit or None
                source_facts["unit"] = event_unit or None
                if unit_conflict:
                    source_facts["unit_conflict"] = "true"
                if event_mapping.get("warehouse") is not None:
                    source_facts["warehouse"] = _warehouse_value(row, event_mapping)
            else:
                event_present = _has_mapped_value(row, event_mapping, EVENT_FIELDS)
                raw_name = _cell_value(_mapped(row, event_mapping, "item_name")) or ""
                raw_unit_cell = _cell_value(_mapped(row, event_mapping, "unit")) or ""
                item_code_value = _cell_value(_mapped(row, event_mapping, "item_code"))
                if item_code_value and re.fullmatch(r"[-+]?\d+\.0+", item_code_value):
                    item_code_value = item_code_value.split(".", 1)[0]
                if not event_present:
                    fields_present = _present_mapped_fields(row, event_mapping, FIELD_NAMES)
                    unmapped_coordinates = _unmapped_cell_coordinates(cells, event_mapping)
                    group_name, group_unit = _split_name_unit(
                        raw_name, raw_unit_cell, item_name_parse_strategy,
                    )
                    group_identity_fields = _present_mapped_fields(
                        row, event_mapping,
                        ("item_name", "item_code", "unit", "article", "manufacturer", "characteristic"),
                    )
                    has_confirmed_group_identity = bool(item_code_value) or bool(
                        group_name and (
                            group_unit
                            or _cell_value(_mapped(row, event_mapping, "article"))
                            or _cell_value(_mapped(row, event_mapping, "manufacturer"))
                            or _cell_value(_mapped(row, event_mapping, "characteristic"))
                        )
                    )
                    if has_confirmed_group_identity:
                        group_count += 1
                        if group_unit:
                            unit_values.add(group_unit)
                        if not item_code_value and group_name:
                            labels_by_group[(_display_repeat_key(group_name), _display_repeat_key(group_unit))] += 1
                            normalized_labels_by_group[(_header_key(group_name), _header_key(group_unit))] += 1
                        group_optional = {
                            field: _cell_value(_mapped(row, event_mapping, field))
                            for field in ("article", "manufacturer", "characteristic", "supplier_code", "supplier_inn", "vat_rate", "currency", "organization")
                        }
                        group_source = {
                            f"group_{field}": _cell_value(_mapped(row, event_mapping, field))
                            for field in FIELD_NAMES if event_mapping.get(field) is not None
                        }
                        group_source["group_currency_source_value"] = _currency_source_cell_value(
                            _mapped(row, event_mapping, "currency")
                        )
                        current_item = _GroupContext(
                            item_code=item_code_value,
                            item_name=group_name,
                            raw_unit=group_unit,
                            group_number=group_count,
                            raw_label=raw_name,
                            optional_facts=group_optional,
                            source_facts=group_source,
                            source_row=row_number,
                        )
                        row_group_id = source_group_id(file_sha256, sheet_name, group_count)
                        row_ledger.append(add_row_ledger(
                            sheet_name, row_number, cells,
                            role="group", status="interpreted",
                            classification_basis={
                                "rule": "identity_fields_without_event_evidence",
                                "identity_fields_present": group_identity_fields,
                                **_currency_ledger_basis(group_source, organization_currency),
                            },
                            group_number=group_count,
                            group_id=row_group_id,
                        ))
                        continue
                    clear_group_context()
                    skipped_row_count += 1
                    row_ledger.append(add_row_ledger(
                        sheet_name, row_number, cells,
                        role="uncertain" if fields_present or unmapped_coordinates else "skipped",
                        status="uncertain" if fields_present or unmapped_coordinates else "ignored",
                        classification_basis={
                            "rule": "no_event_evidence_or_confirmed_group_identity",
                            "mapped_fields_present": fields_present,
                            "unmapped_cell_coordinates": unmapped_coordinates,
                        },
                    ))
                    continue
                if (
                    current_item is not None
                    and not raw_name
                    and not item_code_value
                    and (current_item.item_name or current_item.item_code)
                ):
                    code = current_item.item_code or None
                    name = current_item.item_name
                    event_unit = _cell_value(_mapped(row, event_mapping, "unit")) or ""
                    unit_conflict = _unit_values_conflict(current_item.raw_unit, event_unit)
                    unit = event_unit if unit_conflict else current_item.raw_unit or event_unit
                    group_num = current_item.group_number
                    row_group_id = source_group_id(file_sha256, sheet_name, group_num)
                    raw_group_label = current_item.raw_label
                    row_optional = {
                        field: _cell_value(_mapped(row, event_mapping, field))
                        for field in ("article", "manufacturer", "characteristic", "supplier_code", "supplier_inn", "vat_rate", "currency", "organization", "document_stable_reference", "document_line_number")
                    }
                    row_optional["warehouse"] = _warehouse_value(row, event_mapping)
                    optional = {
                        field: (
                            row_optional.get(field)
                            if field in {"document_stable_reference", "document_line_number"}
                            else row_optional.get(field) or current_item.optional_facts.get(field)
                        )
                        for field in row_optional
                    }
                    source_facts = dict(current_item.source_facts)
                    source_facts.update({
                        field: _cell_value(_mapped(row, event_mapping, field))
                        for field in FIELD_NAMES if event_mapping.get(field) is not None
                    })
                    for field in ("document_stable_reference", "document_line_number"):
                        source_facts[field] = _cell_value(_mapped(row, event_mapping, field))
                    source_facts["group_unit"] = current_item.raw_unit or None
                    source_facts["unit"] = event_unit or None
                    if unit_conflict:
                        source_facts["unit_conflict"] = "true"
                    if event_mapping.get("warehouse") is not None:
                        source_facts["warehouse"] = _warehouse_value(row, event_mapping)
                else:
                    name, unit = _split_name_unit(raw_name, raw_unit_cell, item_name_parse_strategy)
                    if unit:
                        unit_values.add(unit)
                    code = item_code_value or None
                    group_count += 1
                    group_num = group_count
                    row_group_id = source_group_id(file_sha256, sheet_name, group_count)
                    raw_group_label = raw_name
                    if not code:
                        if name:
                            labels_by_group[(_display_repeat_key(name), _display_repeat_key(unit))] += 1
                            normalized_labels_by_group[(_header_key(name), _header_key(unit))] += 1
                    optional = {
                        field: _cell_value(_mapped(row, event_mapping, field))
                        for field in ("article", "manufacturer", "characteristic", "supplier_code", "supplier_inn", "vat_rate", "currency", "organization", "document_stable_reference", "document_line_number")
                    }
                    optional["warehouse"] = _warehouse_value(row, event_mapping)
                    source_facts = {
                        field: _cell_value(_mapped(row, event_mapping, field))
                        for field in FIELD_NAMES if event_mapping.get(field) is not None
                    }
                    if event_mapping.get("warehouse") is not None:
                        source_facts["warehouse"] = _warehouse_value(row, event_mapping)
                    clear_group_context()

            if layout_type == "hierarchical_grouped":
                raw_unit_cell = _cell_value(_mapped(row, event_mapping, "unit")) or ""
                if name and not unit and raw_unit_cell:
                    name, unit = _split_name_unit(name, raw_unit_cell, item_name_parse_strategy)
                if unit:
                    unit_values.add(unit)
            if raw_group_label:
                source_facts["raw_item_label"] = raw_group_label
            source_facts["currency_source_value"] = _currency_source_cell_value(
                _mapped(row, event_mapping, "currency")
            )
            source_facts["reported_unit_price_header"] = _mapped_header(
                active_section.event_headers, event_mapping, "reported_unit_price_gross",
            )
            source_facts["amount_header"] = _mapped_header(
                active_section.event_headers, event_mapping, "amount_gross",
            )
            source_facts["vat_rate_header"] = _mapped_header(
                active_section.event_headers, event_mapping, "vat_rate",
            )
            source_facts["vat_rate_source_value"] = _cell_value(
                _mapped(row, event_mapping, "vat_rate")
            )

            if name and not unit and item_name_parse_strategy != "none":
                name, unit = _split_name_unit(name, unit, item_name_parse_strategy)
            code_key = unicodedata.normalize("NFKC", code).strip() if code else ""
            if code_key:
                item_key = "1c:" + hashlib.sha256(code_key.encode("utf-8")).hexdigest()
                quality = "stable_1c_code"
                current_description = {
                    "unit": unit,
                    **{
                        field: optional.get(field)
                        for field in ("article", "manufacturer", "characteristic")
                    },
                }
                previous_description = codes_by_key.get(item_key)
                if previous_description is None:
                    codes_by_key[item_key] = current_description
                else:
                    conflict = False
                    for field, current_fact in current_description.items():
                        previous_fact = previous_description.get(field)
                        if not previous_fact and current_fact:
                            previous_description[field] = current_fact
                        elif previous_fact and current_fact:
                            if field == "unit":
                                previous_family = normalize_unit_family(previous_fact)
                                current_family = normalize_unit_family(current_fact)
                                differs = previous_family != current_family if previous_family and current_family else _header_key(previous_fact) != _header_key(current_fact)
                            else:
                                differs = _header_key(previous_fact) != _header_key(current_fact)
                            conflict = conflict or differs
                    if conflict:
                        identity_issues.append({"code": "stable_code_description_conflict", "source_row": row_number})
            else:
                identity_material = f"{_header_key(name)}|{_header_key(unit)}"
                if layout_type == "hierarchical_grouped":
                    item_key = "weak:" + hashlib.sha256(f"{identity_material}|group:{group_num}".encode("utf-8")).hexdigest()
                else:
                    item_key = "weak:" + hashlib.sha256(f"{identity_material}|row:{row_number}".encode("utf-8")).hexdigest()
                quality = "missing_stable_code" if name else "missing_item_identity"

            raw_quantity = _mapped(row, event_mapping, "quantity")
            raw_price = _mapped(row, event_mapping, "reported_unit_price_gross")
            raw_amount = _mapped(row, event_mapping, "amount_gross")
            tax_classification = classify_source_tax_basis(source_facts)
            source_facts.update(tax_classification)
            if tax_classification["tax_basis_status"] != "confirmed":
                tax_basis_review_count += 1
                if len(tax_basis_review_rows) < MAX_WARNING_EXAMPLES:
                    tax_basis_review_rows.append(row_number)
            numeric_fields = {
                "quantity": raw_quantity,
                "reported_unit_price_gross": raw_price,
                "amount_gross": raw_amount,
            }
            numeric_values: dict[str, Decimal | None] = {}
            numeric_status: dict[str, str] = {}
            for field, raw_value in numeric_fields.items():
                numeric_values[field], numeric_status[field] = _parse_decimal_result(raw_value)
                source_facts[f"{field}_parse_status"] = numeric_status[field]
            invalid_numeric_fields = {
                field for field, status in numeric_status.items()
                if status in {"invalid", "ambiguous"}
            }
            if invalid_numeric_fields:
                invalid_numeric_event_count += 1
            if layout_type == "hierarchical_grouped" and unit_conflict:
                unit_conflict_count += 1
                if len(unit_conflict_rows) < MAX_WARNING_EXAMPLES:
                    unit_conflict_rows.append(row_number)
            quantity = numeric_values["quantity"]
            reported_price = numeric_values["reported_unit_price_gross"]
            amount = numeric_values["amount_gross"]
            currency_classification = classify_source_currency(
                source_facts, optional, organization_currency=organization_currency,
            )
            source_facts.update({
                "currency_status": currency_classification["status"],
                "currency_code": currency_classification["code"],
                "currency_basis": currency_classification["basis"],
                "currency_default_applied": currency_classification["default_applied"],
                "organization_currency": organization_currency if currency_classification["default_applied"] else None,
                "currency_source_value": currency_classification["source_value"],
                "group_currency_source_value": currency_classification["group_source_value"],
                "currency_evidence": [list(item) for item in currency_classification["evidence"]],
            })
            if currency_classification["status"] != "confirmed":
                currency_review_count += 1
                if len(currency_review_rows) < MAX_WARNING_EXAMPLES:
                    currency_review_rows.append(row_number)
            document_reference = _cell_value(_mapped(row, event_mapping, "document_reference")) or ""
            explicit_document_type = _mapped(row, event_mapping, "document_type")
            document_type = _document_type_value(explicit_document_type, document_reference)
            operation_kind, operation_status, operation_basis = _classify_purchase_operation(
                explicit_document_type,
                document_reference,
                quantity=quantity,
                reported_price=reported_price,
                amount=amount,
            )
            source_facts.update({
                "operation_kind": operation_kind,
                "operation_status": operation_status,
                "operation_basis": operation_basis,
            })
            if operation_status != "confirmed" and len(operation_review_rows) < MAX_WARNING_EXAMPLES:
                operation_review_rows.append(row_number)
            preserve_unclassified_arithmetic = (
                operation_kind == "unknown"
                and operation_status == "uncertain"
                and operation_basis == "unrecognized_document_operation"
                and not any(value is not None and value < 0 for value in (quantity, reported_price, amount))
            )
            may_calculate_price = operation_kind in {"receipt", "advance_report"} and operation_status == "confirmed"
            # Keep the legacy exact amount/quantity arithmetic for an otherwise
            # unclassified row, but its operation status keeps it out of offers.
            may_calculate_price = may_calculate_price or preserve_unclassified_arithmetic
            effective_price = (
                _effective_unit_price(amount, quantity, reported_price)
                if not invalid_numeric_fields and may_calculate_price
                else None
            )
            date_value = _date_value(_mapped(row, event_mapping, "document_date"))
            if date_value:
                event_dates.append(date_value)
            if document_type:
                type_counts[document_type] += 1
            item_keys.add(item_key)
            event_id = f"{file_sha256}:{sheet_name}:{row_number}"
            parsed_event = ParsedEvent(
                item_key=item_key,
                item_code=code,
                item_name=name,
                raw_unit=unit,
                unit_family=normalize_unit_family(unit),
                identity_quality=quality,
                group_number=group_num,
                source_row=row_number,
                document_date=date_value,
                document_type=document_type,
                document_reference=document_reference,
                counterparty=_cell_value(_mapped(row, event_mapping, "counterparty")) or "",
                contract=_cell_value(_mapped(row, event_mapping, "contract")) or "",
                quantity=_decimal_text(quantity),
                reported_unit_price_gross=_decimal_text(reported_price),
                effective_unit_price_gross=_decimal_text(effective_price),
                amount_gross=_decimal_text(amount),
                price_usable=effective_price is not None and not invalid_numeric_fields and not unit_conflict,
                optional_facts=optional,
                source_facts=source_facts,
                operation_kind=operation_kind,
                operation_status=operation_status,
                operation_basis=operation_basis,
            )
            events.append(parsed_event)
            uncertainty_codes = []
            if invalid_numeric_fields:
                uncertainty_codes.append("invalid_or_ambiguous_numeric_value")
            if unit_conflict:
                uncertainty_codes.append("group_event_unit_conflict")
            if currency_classification["status"] != "confirmed":
                uncertainty_codes.append(f"currency_{currency_classification['status']}")
            if tax_classification["tax_basis_status"] != "confirmed":
                uncertainty_codes.append(f"tax_basis_{tax_classification['tax_basis_status']}")
            if not name:
                uncertainty_codes.append("item_identity_missing")
            if operation_status == "uncertain":
                uncertainty_codes.append("operation_type_uncertain")
            elif operation_status == "review_required":
                uncertainty_codes.append("operation_price_impact_unresolved")
            row_ledger.append(add_row_ledger(
                sheet_name, row_number, cells,
                role="event",
                status="uncertain" if uncertainty_codes else "interpreted",
                classification_basis={
                    "rule": "mapped_event_evidence",
                    "event_fields_present": _present_mapped_fields(row, event_mapping, EVENT_FIELDS),
                    "event_context_fields_present": _present_mapped_fields(
                        row, event_mapping,
                        ("document_date", "document_type", "document_reference", "counterparty", "contract"),
                    ),
                    "numeric_parse_status": {
                        field: numeric_status[field]
                        for field in numeric_fields if event_mapping.get(field) is not None
                    },
                    "operation_kind": operation_kind,
                    "operation_status": operation_status,
                    "operation_basis": operation_basis,
                    "currency_status": currency_classification["status"],
                    "currency_code": currency_classification["code"],
                    "currency_basis": currency_classification["basis"],
                    "currency_source_value": currency_classification["source_value"],
                    "group_currency_source_value": currency_classification["group_source_value"],
                    "currency_evidence": [list(item) for item in currency_classification["evidence"]],
                    "reported_unit_price_header": source_facts["reported_unit_price_header"],
                    "amount_header": source_facts["amount_header"],
                    "vat_rate_source_value": source_facts["vat_rate_source_value"],
                    "vat_rate_header": source_facts["vat_rate_header"],
                    **tax_classification,
                    "uncertainty_codes": uncertainty_codes,
                    **({"group_path": event_group_path} if event_group_path else {}),
                },
                group_number=group_num,
                group_id=row_group_id,
                event_id=event_id,
            ))

        document_identity = _classify_document_line_identities(events)
        document_identity_review_rows: list[int] = []
        event_identity_by_id: dict[str, dict[str, object]] = {}
        for index, event in enumerate(events):
            classification = document_identity[event.source_row]
            source_facts = dict(event.source_facts)
            source_facts.update({
                "document_identity_status": classification["status"],
                "document_identity_basis": classification["basis"],
                "document_identity_key_sha256": classification["key_sha256"],
                "document_identity_conflict_fields": classification["conflict_fields"],
                "document_identity_related_source_rows": classification["related_source_rows"],
                "document_identity_related_source_count": classification["related_source_count"],
            })
            event = replace(
                event,
                price_usable=event.price_usable and classification["status"] != "conflict",
                source_facts=source_facts,
            )
            events[index] = event
            event_id = f"{file_sha256}:{sheet_name}:{event.source_row}"
            event_identity_by_id[event_id] = classification
            if classification["status"] == "conflict":
                document_identity_review_rows.append(event.source_row)

        if event_identity_by_id:
            updated_ledger: list[ParsedSourceRow] = []
            for entry in row_ledger:
                classification = event_identity_by_id.get(entry.event_id or "")
                if classification is None:
                    updated_ledger.append(entry)
                    continue
                basis = dict(entry.classification_basis)
                basis.update({
                    "document_identity_status": classification["status"],
                    "document_identity_basis": classification["basis"],
                    "document_identity_key_sha256": classification["key_sha256"],
                    "document_identity_conflict_fields": classification["conflict_fields"],
                    "document_identity_related_source_rows": classification["related_source_rows"],
                    "document_identity_related_source_count": classification["related_source_count"],
                })
                status = entry.status
                if classification["status"] == "conflict":
                    uncertainty_codes = list(basis.get("uncertainty_codes", []))
                    if "document_identity_conflict" not in uncertainty_codes:
                        uncertainty_codes.append("document_identity_conflict")
                    basis["uncertainty_codes"] = uncertainty_codes
                    status = "uncertain"
                updated_ledger.append(replace(entry, status=status, classification_basis=basis))
            row_ledger = updated_ledger

        workbook.close()
        repeated_display_labels = sum(1 for count in labels_by_group.values() if count > 1)
        normalized_display_collisions = sum(1 for count in normalized_labels_by_group.values() if count > 1)
        missing_code_count = sum(1 for event in events if event.item_code is None)
        supplier_missing_count = sum(1 for event in events if not event.counterparty)
        distinct_counterparty_count = len({event.counterparty for event in events if event.counterparty})
        unit_vocabulary_count = len(unit_values)
        unusable_price_count = sum(1 for event in events if not event.price_usable)
        code_conflict_count = len(identity_issues)
        type_count_pairs = type_counts.most_common(50)
        bounded_type_counts = dict(type_count_pairs)
        other_type_event_count = sum(type_counts.values()) - sum(bounded_type_counts.values())
        warnings: list[dict] = []
        if missing_code_count:
            warnings.append({"code": "missing_stable_code", "count": missing_code_count, "message": "В отчёте не выгружен код номенклатуры. История будет импортирована, но идентификация одинаковых позиций будет менее надёжной."})
        if repeated_display_labels:
            warnings.append({"code": "repeated_display_label_groups", "count": repeated_display_labels, "message": "Обнаружены повторяющиеся подписи групп без кода 1С; их каноническая идентичность неизвестна, группы сохранены раздельно без объединения."})
        if supplier_missing_count:
            warnings.append({"code": "events_without_supplier", "count": supplier_missing_count, "message": "Часть событий не содержит контрагента; такие события сохраняются."})
        if unusable_price_count:
            warnings.append({"code": "events_without_usable_price", "count": unusable_price_count, "message": "События без цены или суммы сохраняются без пригодной цены."})
        operation_review_count = sum(event.operation_status != "confirmed" for event in events)
        if operation_review_count:
            warnings.append({
                "code": "operations_requiring_review",
                "count": operation_review_count,
                "source_rows": operation_review_rows,
                "message": "Тип операции не подтверждён или её влияние на историческую цену не установлено. Исходные значения сохранены; безопасное сопоставление запрещено.",
            })
        if document_identity_review_rows:
            warnings.append({
                "code": "document_identity_conflicts",
                "count": len(document_identity_review_rows),
                "source_rows": document_identity_review_rows[:MAX_WARNING_EXAMPLES],
                "message": "Один устойчивый идентификатор строки документа связан с различающимися товарами или финансовыми реквизитами. Исходные события сохранены раздельно; спорная цена исключена из безопасного совпадения.",
            })
        if currency_review_count:
            warnings.append({
                "code": "currency_requiring_review",
                "count": currency_review_count,
                "source_rows": currency_review_rows,
                "message": "Валюта части закупочных событий отсутствует, не распознана или конфликтует с другими исходными признаками. Исходные данные сохранены; безопасное сопоставление таких цен запрещено.",
            })
        if tax_basis_review_count:
            warnings.append({
                "code": "tax_basis_requiring_review",
                "count": tax_basis_review_count,
                "source_rows": tax_basis_review_rows,
                "message": "Налоговая база части исторических цен не подтверждена или противоречива. Исходные суммы и цены сохранены; безопасное сопоставление таких цен запрещено.",
            })
        if invalid_numeric_event_count:
            warnings.append({
                "code": "events_with_invalid_numeric_values",
                "count": invalid_numeric_event_count,
                "message": "В числовых полях событий есть некорректные или неоднозначные значения; исходный текст сохранён, цена не используется для безопасного совпадения.",
            })
        if unit_conflict_count:
            source_rows_text = ", ".join(str(row) for row in unit_conflict_rows)
            warnings.insert(0, {
                "code": "group_event_unit_conflicts",
                "count": unit_conflict_count,
                "source_rows": unit_conflict_rows,
                "message": "Единица события противоречит единице группы. "
                f"Строки: {source_rows_text}. Исходные значения сохранены, цена исключена из безопасного сопоставления.",
            })
        if code_conflict_count:
            warnings.append({"code": "stable_code_identity_conflict", "count": code_conflict_count, "message": "У одного кода обнаружены различные описательные данные или единицы; факты сохранены для проверки."})
        group_event_code_conflicts = sum(issue["code"] == "group_event_code_conflict" for issue in identity_issues)
        if group_event_code_conflicts:
            warnings.append({"code": "group_event_code_conflict", "count": group_event_code_conflicts, "message": "Код из строки события отличается от кода группы; для идентичности сохранён код группы, оба исходных значения оставлены в provenance."})
        if not events:
            raise OneCImportError("В выбранной структуре не найдены строки событий закупки.")
        if planned_sections is not None and len(section_history) != len(planned_sections):
            raise OneCImportError("Реестр разбора не содержит все подтверждённые области плана.")
        if (
            len({row.source_row for row in row_ledger}) != len(row_ledger)
            or row_ledger != sorted(row_ledger, key=lambda row: row.source_row)
            or any(
                not re.fullmatch(r"[a-f0-9]{64}", row.evidence_sha256)
                or row.evidence_cell_count <= 0
                or not row.classification_basis.get("section_id")
                or not row.classification_basis.get("section_schema_sha256")
                and row.classification_basis.get("section_id") != "preamble"
                for row in row_ledger
            )
        ):
            raise OneCImportError("Не удалось подтвердить полноту реестра строк XLSX.")
        event_ledger = {row.event_id: row for row in row_ledger if row.role == "event"}
        expected_event_ids = {f"{file_sha256}:{sheet_name}:{event.source_row}" for event in events}
        if set(event_ledger) != expected_event_ids:
            raise OneCImportError("Реестр строк не совпадает с обработанными событиями закупки.")
        group_ledger = {
            row.group_number: row
            for row in row_ledger if row.role == "group" and row.group_number is not None
        }
        section_layout_by_id = {section.section_id: section.layout_type for section in section_history}
        for row in row_ledger:
            if row.role == "event":
                section_id = row.classification_basis.get("section_id")
                section_layout = section_layout_by_id.get(section_id)
                if section_layout == "flat":
                    # A flat purchase row is its own pseudo group; only flat
                    # sections may use this fallback in the ledger check.
                    group_ledger.setdefault(row.group_number, row)
                elif section_layout == "hierarchical_grouped":
                    group_entry = group_ledger.get(row.group_number)
                    if (
                        group_entry is None
                        or group_entry.group_id != row.group_id
                        or group_entry.classification_basis.get("section_id") != section_id
                        or group_entry.source_row >= row.source_row
                    ):
                        raise OneCImportError(
                            f"Строка {row.source_row}: запись события не связана с подтверждённой группой этой секции."
                        )
                else:
                    raise OneCImportError(
                        f"Строка {row.source_row}: в реестре события отсутствует подтверждённая секция."
                    )
        if len(group_ledger) != group_count:
            raise OneCImportError("Реестр строк не совпадает с числом групп snapshot.")
        for event in events:
            entry = event_ledger.get(f"{file_sha256}:{sheet_name}:{event.source_row}")
            if (
                entry is None
                or entry.group_number != event.group_number
                or entry.group_id != source_group_id(file_sha256, sheet_name, event.group_number)
            ):
                raise OneCImportError("Ссылка события в реестре строк повреждена.")
        if any(
            header_row_number not in {row.source_row for row in row_ledger if row.role == "header"}
            for header_row_number in selected_header_roles
        ):
            raise OneCImportError("Реестр строк не содержит выбранные заголовки XLSX.")
        planned_layout_types = {section.layout_type for section in section_history}
        result_layout_type = (
            next(iter(planned_layout_types))
            if len(planned_layout_types) == 1 else "mixed"
        )
        interpretation_payload = {
            "parser_version": PARSER_VERSION,
            "sheet_name": sheet_name,
            "layout_type": result_layout_type,
            "header_row": header_row,
            "group_header_row": group_header_row,
            "event_header_row": event_header_row,
            "headers": headers,
            "group_headers": group_headers,
            "header_signature": header_signature(headers),
            "group_header_signature": group_header_signature,
            "event_header_signature": event_header_signature,
            "group_field_mapping": {key: initial_group_mapping[key] for key in sorted(initial_group_mapping)},
            "event_field_mapping": {key: initial_event_mapping[key] for key in sorted(initial_event_mapping)},
            "sections": [
                {
                    "section_index": section.section_index,
                    "section_id": section.section_id,
                    "start_row": section.start_row,
                    "signature": section.signature,
                    "group_header_signature": section.group_header_signature,
                    "event_header_signature": section.event_header_signature,
                    "group_mapping": {
                        key: section.group_mapping[key] for key in sorted(section.group_mapping)
                    },
                    "event_mapping": {
                        key: section.event_mapping[key] for key in sorted(section.event_mapping)
                    },
                }
                for section in section_history
            ],
            "item_name_parse_strategy": item_name_parse_strategy,
        }
        if planned_sections is not None:
            interpretation_payload.update({
                "structure_plan_sha256": structure_plan_sha256,
                "planned_regions": [
                    {
                        "region_id": section.plan_region_id,
                        "section_id": section.section_id,
                        "start_row": section.start_row,
                        "layout_signature": section.signature,
                    }
                    for section in section_history
                    if section.plan_region_id is not None
                ],
            })
        interpretation_sha256 = compute_interpretation_sha256(interpretation_payload)
        row_ledger_sha256 = compute_row_ledger_sha256(
            row_ledger,
            source_sha256=file_sha256,
            sheet_name=sheet_name,
            parser_version=PARSER_VERSION,
            interpretation_sha256=interpretation_sha256,
        )
        return ParsedWorkbook(
            filename=Path(filename).name[:255], file_sha256=file_sha256, sheet_name=sheet_name,
            header_row=header_row, headers=headers,
            header_signature=(
                hashlib.sha256(json.dumps(
                    [section.signature for section in section_history], separators=(",", ":"),
                ).encode()).hexdigest()
                if result_layout_type == "mixed"
                else hashlib.sha256(json.dumps([
                    group_header_signature or header_signature(group_headers),
                    event_header_signature or header_signature(headers),
                ], separators=(",", ":")).encode()).hexdigest()
                if result_layout_type == "hierarchical_grouped" and group_header_row != event_header_row
                else header_signature(headers)
            ),
            layout_type=result_layout_type, field_mapping=initial_event_mapping,
            group_header_row=group_header_row, event_header_row=event_header_row,
            group_headers=list(group_headers), group_field_mapping=initial_group_mapping,
            event_field_mapping=initial_event_mapping,
            group_header_signature=group_header_signature or (header_signature(group_headers) if group_headers else None),
            event_header_signature=event_header_signature or header_signature(headers),
            item_name_parse_strategy=item_name_parse_strategy, events=events,
            item_count=len(item_keys), group_count=group_count,
            physical_row_count=physical_row_count,
            distinct_counterparty_count=distinct_counterparty_count,
            unit_vocabulary_count=unit_vocabulary_count,
            period_start=min(event_dates) if event_dates else None,
            period_end=max(event_dates) if event_dates else None,
            document_type_counts=bounded_type_counts, document_type_other_event_count=other_type_event_count,
            supplier_missing_count=supplier_missing_count,
            unusable_price_count=unusable_price_count, missing_code_count=missing_code_count,
            repeated_display_label_count=repeated_display_labels,
            normalized_display_collision_count=normalized_display_collisions,
            code_conflict_count=code_conflict_count,
            skipped_row_count=skipped_row_count,
            warnings=warnings,
            row_ledger=row_ledger,
            row_ledger_interpretation_sha256=interpretation_sha256,
            row_ledger_sha256=row_ledger_sha256,
        )
    except OneCImportError:
        raise
    except Exception as exc:
        raise OneCImportError("Не удалось разобрать выбранный лист XLSX.") from exc
    finally:
        try:
            workbook.close()
        finally:
            if normalized:
                normalized.unlink(missing_ok=True)


def summarize_rows(parsed: ParsedWorkbook) -> list[dict]:
    return parsed.sample()


__all__ = [
    "CURRENCY_CLASSIFICATION_PARSER_VERSION", "DOCUMENT_IDENTITY_CLASSIFICATION_PARSER_VERSION", "FIELD_ALIASES", "MAX_PREVIEW_ROWS", "PARSER_VERSION", "ROW_EVIDENCE_FORMAT", "ROW_LEDGER_VERSION",
    "TAX_BASIS_CLASSIFICATION_PARSER_VERSION", "classify_source_tax_basis",
    "SUPPORTED_PROFILE_PARSER_VERSIONS", "ParsedSourceRow", "ParsedWorkbook",
    "OneCImportError", "classify_source_currency", "detect_workbook", "header_signature", "inspect_sheet", "normalize_currency_code", "parse_workbook",
    "preflight_xlsx", "compute_row_ledger_sha256", "source_group_id", "verify_row_ledger_source",
]
