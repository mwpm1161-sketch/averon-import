"""Read-only retrieval and conservative matching for historical 1C purchases."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from types import MappingProxyType
import re
import threading
import unicodedata

from rapidfuzz import fuzz

from averon_import.core.unit_normalization import normalize_unit_family
from averon_import.services.one_c_history.read_model import (
    OneCHistoryCatalogSnapshot,
    OneCHistoryEvent,
    OneCHistoryItem,
    OneCHistoryReadError,
    OneCHistoryVariant,
)
from averon_import.services.one_c_history.repository import OneCHistoryRepository
from averon_import.services.one_c_history.xlsx_import import normalize_currency_code
from averon_import.services.sourcing.matching import OfferMatcher
from averon_import.services.sourcing.material_identity import normalize_concrete, technical_markers
from averon_import.services.sourcing.models import (
    HistorySafeMatchBasis,
    HistoryRetrievalClassification,
    MatchDecision,
    MatchResult,
    Offer,
    ProductIntent,
    SourcingProviderCapabilities,
    SourcingProviderRuntimeState,
)
from averon_import.services.sourcing.history_identity import (
    HISTORY_IDENTITY_NORMALIZER_REVISION,
    history_name_signature,
    history_name_signature_digest,
)
from averon_import.services.sourcing.history_policy import MAX_FUZZY_RETRIEVAL_RANK
from averon_import.services.sourcing.providers.base import SourcingProviderCachePolicy


_MAX_PROVIDER_LIMIT = MAX_FUZZY_RETRIEVAL_RANK
_MIN_FUZZY_SCORE = 58
_WAREHOUSE_DISPLAY_MAX_BYTES = 128
_COUNTERPARTY_DISPLAY_MAX_BYTES = 120
_SAFE_PRICE_DOCUMENT_TYPES = {
    "поступление товаров и услуг",
    "авансовый отчет",
}
_MATCHER_ARTICLE_TRANSLATION = str.maketrans({
    "а": "a", "в": "v", "е": "e", "з": "z", "и": "i", "к": "k",
    "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
    "с": "s", "т": "t", "у": "u", "х": "x", "э": "e",
})


def _effective_history_currency(event: OneCHistoryEvent | None) -> tuple[str, str]:
    """Expose only a confirmed, source-backed currency; never invent a default."""
    if event is None:
        return "", "missing"
    if event.currency_status != "confirmed":
        return "", event.currency_status
    code, valid = normalize_currency_code(event.currency_code or event.currency)
    if not valid or not code:
        return "", "uncertain"
    basis = "company_default" if event.currency_basis == "company_default" else "source"
    return code, basis


def _intent_currency_target(intent: ProductIntent) -> tuple[str | None, bool]:
    targets: set[str] = set()
    found = False
    invalid = False
    for values in (intent.attributes, intent.required_attributes, intent.preferred_attributes):
        for key, value in values.items():
            normalized_key = unicodedata.normalize("NFKC", str(key)).casefold().replace("ё", "е").strip()
            if normalized_key not in {"currency", "expected_currency", "валюта"}:
                continue
            candidates = value if isinstance(value, (list, tuple, set)) else (value,)
            for candidate in candidates:
                if candidate is None or candidate == "":
                    continue
                found = True
                code, valid = normalize_currency_code(candidate)
                if not valid or not code:
                    invalid = True
                else:
                    targets.add(code)
    if not found:
        return None, True
    if invalid or len(targets) != 1:
        return None, False
    return next(iter(targets)), True


def _currency_query_match(intent: ProductIntent, source_currency: str) -> bool | None:
    target, valid = _intent_currency_target(intent)
    if target is None:
        return None if valid else False
    source_code, source_valid = normalize_currency_code(source_currency)
    return bool(source_valid and source_code == target)


def _bounded_display_text(value: object, max_bytes: int) -> tuple[str, bool]:
    if not isinstance(value, str):
        return "", False
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        return "", True
    if len(encoded) <= max_bytes:
        return value, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


class HistoryMatchOutcome(str, Enum):
    SAFE_MATCH = "SAFE_MATCH"
    REVIEW = "REVIEW"
    NO_MATCH = "NO_MATCH"


@dataclass(frozen=True, slots=True)
class HistoryLookupResult:
    outcome: HistoryMatchOutcome
    available: bool
    selected_offer: Offer | None = None
    candidates: tuple[Offer, ...] = ()
    match_results: tuple[MatchResult, ...] = ()
    reason_code: str = ""
    safe_basis: HistorySafeMatchBasis | None = None
    catalog_version: str = ""


@dataclass(frozen=True, slots=True)
class _IndexedVariant:
    variant: OneCHistoryVariant
    exact_name_key: str
    name_key: str
    characteristic_key: str
    article_key: str
    unit_family: str | None
    matcher_article_key: str
    normalized_name_signature: str | None
    normalized_unit_family: str | None


@dataclass(frozen=True, slots=True)
class _IndexedItem:
    item: OneCHistoryItem
    searchable_variants: tuple[OneCHistoryVariant, ...]
    indexed_variants: tuple[_IndexedVariant, ...]
    selected_price_event: OneCHistoryEvent | None


@dataclass(frozen=True, slots=True)
class _Projection:
    version: str
    items: tuple[_IndexedItem, ...]
    exact_article_index: Mapping[str, tuple[tuple[int, int], ...]]
    matcher_article_item_ids: Mapping[str, frozenset[str]]
    exact_name_unit_index: Mapping[tuple[str, str], tuple[tuple[int, int], ...]]
    loose_name_unit_item_ids: Mapping[tuple[str, str], frozenset[str]]
    structured_identity_index: Mapping[tuple[str, str, str], tuple[tuple[int, int], ...]]
    normalized_name_unit_index: Mapping[tuple[str, str], tuple[tuple[int, int], ...]]


@dataclass(frozen=True, slots=True)
class _RetrievedItem:
    indexed: _IndexedItem
    variant: OneCHistoryVariant
    score: float
    classification: HistoryRetrievalClassification = HistoryRetrievalClassification.FUZZY


def normalize_product_search_text(value: object) -> str:
    """Conservatively normalize product text without discarding identifiers."""

    text = unicodedata.normalize("NFKC", str(value or "")).casefold().replace("ё", "е")
    return " ".join(text.replace("×", "x").replace("х", "x").split())


def normalize_exact_source_name(value: object) -> str:
    """Exact source-name key; punctuation, token order, and model characters stay significant."""

    text = unicodedata.normalize("NFKC", str(value or "")).casefold().replace("ё", "е")
    return " ".join(text.replace("\u00a0", " ").split())


def _manual_search_key(value: object) -> str:
    """Retrieval-only key that tolerates spacing around compact technical tokens."""
    normalized = normalize_product_search_text(normalize_concrete(value))
    return re.sub(r"[^\w]+", "", normalized, flags=re.UNICODE)


def _loose_name_collision_key(value: object) -> str:
    """Negative-only diagnostic key used to reject punctuation/spacing collisions."""

    return re.sub(r"[\W_]+", "", normalize_exact_source_name(value))


_SPECIFICATION_TOKEN_RE = re.compile(
    r"(?:\b(?:dn|pn|ip)\s*\d+[a-zа-я0-9-]*\b"
    r"|\b[a-zа-я]-\d+[a-zа-я0-9-]*\b"
    r"|\b[a-z]{2,4}-\d+(?:-\d+){1,3}[a-z0-9-]*\b"
    r"|\b\d{2,4}-\d{2,4}(?:-\d{2,4})*\b"
    r"|\b\d+(?:[xх×]\d+)+(?:\s*(?:мм|см|м|в|а|квт|кг))?\b)",
    re.IGNORECASE,
)


def _valid_purchase_date(value: str) -> date | None:
    try:
        parsed = date.fromisoformat(str(value or ""))
    except (TypeError, ValueError):
        return None
    return parsed if parsed <= datetime.now(timezone.utc).date() else None


def _matcher_article_key(value: object) -> str:
    """Detect article equivalences understood by the existing matcher for ambiguity checks."""

    normalized = normalize_product_search_text(value).translate(_MATCHER_ARTICLE_TRANSLATION)
    return re.sub(r"[^\w]+", "", normalized)


def _bounded_limit(value: int) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError, OverflowError):
        return 20
    return max(0, min(limit, _MAX_PROVIDER_LIMIT))


def _event_sort_key(event: OneCHistoryEvent) -> tuple[str, int, str]:
    return event.document_date, event.source_row, event.event_id


def _selected_price_event(events: tuple[OneCHistoryEvent, ...]) -> OneCHistoryEvent | None:
    """Select the newest price-bearing source event, retaining conflicts for REVIEW."""
    price_bearing = [
        event for event in events
        if event.price_usable
        and event.provenance_valid
        and event.numeric_values_valid
        and event.effective_unit_price_gross is not None
        and event.effective_unit_price_gross.is_finite()
    ]
    return max(price_bearing, key=_event_sort_key, default=None)


def _history_price_source_eligible(event: OneCHistoryEvent) -> bool:
    """A historical price is safe only for a known purchase operation and positive quantity."""
    quantity = event.quantity
    price = event.effective_unit_price_gross
    document_type = unicodedata.normalize("NFKC", event.document_type).casefold().replace("ё", "е").strip()
    operation_metadata_present = any((event.operation_kind, event.operation_status, event.operation_basis))
    if operation_metadata_present:
        operation_confirmed = (
            event.operation_status == "confirmed"
            and event.operation_kind in {"receipt", "advance_report"}
            and event.operation_basis in {
                "document_type_and_reference_agree", "explicit_document_type", "document_reference",
            }
        )
    else:
        # Snapshots produced before operation classification retain their established contract.
        operation_confirmed = document_type in _SAFE_PRICE_DOCUMENT_TYPES
    currency_code, currency_valid = normalize_currency_code(event.currency_code or event.currency)
    return bool(
        event.provenance_valid
        and event.numeric_values_valid
        and event.tax_basis_status == "confirmed"
        and event.tax_basis == "gross_including_vat"
        and event.currency_status == "confirmed"
        and currency_valid
        and bool(currency_code)
        and event.price_usable
        and event.document_identity_status not in {"conflict", "legacy_document_identity_unverified"}
        and quantity is not None
        and quantity.is_finite()
        and quantity > 0
        and price is not None
        and price.is_finite()
        and price > 0
        and document_type in _SAFE_PRICE_DOCUMENT_TYPES
        and operation_confirmed
    )


def _later_event_requires_review(
    events: tuple[OneCHistoryEvent, ...], selected: OneCHistoryEvent | None,
) -> bool:
    """A newer event with unproven price impact prevents a safe historical match."""
    if selected is None:
        return False
    selected_key = _event_sort_key(selected)
    return any(
        event.event_id != selected.event_id
        and (not event.document_date or _event_sort_key(event) > selected_key)
        and not _history_price_source_eligible(event)
        for event in events
    )


def confirmed_supplier_purchases(item: OneCHistoryItem) -> tuple[OneCHistoryEvent, ...]:
    """Keep the last confirmed price per counterparty after any unresolved change."""
    if not item.provenance_valid or item.integrity_conflicts or not item.events:
        return ()
    if any(not event.document_date or event.item_id != item.item_id for event in item.events):
        return ()
    by_supplier: dict[str, OneCHistoryEvent] = {}
    for event in sorted(item.events, key=_event_sort_key, reverse=True):
        # A later return or adjustment may affect any earlier purchase.
        if not _history_price_source_eligible(event) or _valid_purchase_date(event.document_date) is None:
            break
        supplier = normalize_exact_source_name(event.counterparty)
        by_supplier.setdefault(supplier, event)
    return tuple(
        event for event in by_supplier.values()
        if _effective_history_currency(event)[0] == "RUB"
        and event.price_basis == "gross_including_vat"
        and event.event_id
    )


def _intent_queries(intent: ProductIntent) -> tuple[str, ...]:
    values = [intent.normalized_name, normalize_concrete(intent.normalized_name), intent.model, intent.article, *intent.search_queries]
    if len(intent.normalized_name) > 300:
        values.insert(1, intent.normalized_name[-200:])
    normalized = []
    for value in values:
        text = normalize_product_search_text(str(value or "")[:300])
        if text and text not in normalized:
            normalized.append(text)
    return tuple(normalized[:8])


def _best_variant(
    indexed: _IndexedItem,
    intent: ProductIntent,
    queries: tuple[str, ...],
    requested: dict[str, set[str]],
    requested_family: str | None,
) -> tuple[OneCHistoryVariant, float]:
    intent_name = normalize_product_search_text(intent.normalized_name)
    intent_article = normalize_product_search_text(intent.article)
    intent_matcher_article = _matcher_article_key(intent.article)
    intent_model = normalize_product_search_text(intent.model)
    best_variant = indexed.indexed_variants[0]
    best_score = -1.0
    for cached in indexed.indexed_variants:
        variant = cached.variant
        name = cached.name_key
        characteristic = cached.characteristic_key
        article = cached.article_key or normalize_product_search_text(indexed.item.article)
        score = 0.0
        if intent_article and article and intent_article == article:
            score = 1000.0
        elif intent_article and article and intent_matcher_article == cached.matcher_article_key:
            # Broader matcher-equivalent identifiers are retrieval signals only.
            score = 990.0
        if intent_name and name and intent_name == name:
            score = max(score, 900.0)
        if intent_model and characteristic and intent_model == characteristic:
            score = max(score, 950.0)
        if intent_model and name and intent_model in name:
            score = max(score, 850.0)
        search_fields = tuple(value for value in (name, characteristic, article) if value)
        for query in queries:
            for field in search_fields:
                score = max(
                    score,
                    float(fuzz.WRatio(query, field)),
                    float(fuzz.token_set_ratio(query, field)) * 0.92,
                )
        if score >= _MIN_FUZZY_SCORE and score < 990:
            if requested:
                markers = technical_markers(f"{name} {characteristic}")
                if any(key in markers and markers[key] != value for key, value in requested.items()):
                    score = 0.0
                elif all(markers.get(key) == value for key, value in requested.items()):
                    score += 100
            if requested_family and requested_family == cached.unit_family and score:
                score += 50
        if score > best_score or (
            score == best_score
            and (variant.first_source_row, variant.variant_id)
            < (best_variant.variant.first_source_row, best_variant.variant.variant_id)
        ):
            best_variant, best_score = cached, score
    return best_variant.variant, best_score


class OneCHistoryProvider:
    """A non-live provider adapter backed by the active OneC history snapshot."""

    key = "one_c_history"
    label = "История закупок 1С"
    cache_policy = SourcingProviderCachePolicy(cache_search_results=False)
    capabilities = SourcingProviderCapabilities(
        supports_price=True,
        supports_availability=False,
        supports_product_url=False,
        supports_article_search=True,
        supports_model_search=True,
        supports_catalog_version=True,
    )

    def __init__(self, repository: OneCHistoryRepository, *, matcher: OfferMatcher | None = None):
        self.repository = repository
        self.matcher = matcher or OfferMatcher()
        self._cache_lock = threading.RLock()
        self._projection: _Projection | None = None
        self._projection_build_count = 0

    def _load_projection(self) -> _Projection | None:
        with self._cache_lock:
            try:
                active_version = self.repository.catalog_version()
            except OneCHistoryReadError:
                self._projection = None
                raise
            if active_version is None:
                self._projection = None
                return None
            if self._projection is not None and self._projection.version == active_version:
                return self._projection
            snapshot = self.repository.read_catalog_snapshot()
            if snapshot is None:
                self._projection = None
                return None
            projection = self._build_projection(snapshot)
            self._projection = projection
            self._projection_build_count += 1
            return projection

    @staticmethod
    def _build_projection(snapshot: OneCHistoryCatalogSnapshot) -> _Projection:
        indexed_items: list[_IndexedItem] = []
        exact_article_index: dict[str, list[tuple[int, int]]] = defaultdict(list)
        matcher_article_item_ids: dict[str, set[str]] = defaultdict(set)
        exact_name_unit_index: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
        loose_name_unit_item_ids: dict[tuple[str, str], set[str]] = defaultdict(set)
        structured_identity_index: dict[tuple[str, str, str], list[tuple[int, int]]] = defaultdict(list)
        normalized_name_unit_index: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
        for item in snapshot.items:
            variants = item.variants or (
                OneCHistoryVariant(
                    variant_id=f"{item.item_id}:canonical",
                    item_name=item.display_name,
                    raw_unit=item.raw_unit,
                    unit_family=item.unit_family,
                    article=item.article,
                    manufacturer=item.manufacturer,
                    characteristic=item.characteristic,
                    first_source_row=0,
                    # A canonical summary is useful for REVIEW retrieval, but
                    # it cannot replace missing descriptive-variant provenance.
                    provenance_valid=False,
                ),
            )
            variants = tuple(sorted(variants, key=lambda variant: (variant.first_source_row, variant.variant_id)))
            indexed_variants: list[_IndexedVariant] = []
            item_index = len(indexed_items)
            for variant_index, variant in enumerate(variants):
                article = variant.article or item.article
                manufacturer = variant.manufacturer or item.manufacturer
                cached = _IndexedVariant(
                    variant=variant,
                    exact_name_key=normalize_exact_source_name(variant.item_name),
                    name_key=normalize_product_search_text(variant.item_name),
                    characteristic_key=normalize_product_search_text(variant.characteristic),
                    article_key=normalize_product_search_text(article),
                    unit_family=normalize_unit_family(variant.raw_unit),
                    matcher_article_key=_matcher_article_key(article),
                    normalized_name_signature=history_name_signature(variant.item_name),
                    normalized_unit_family=_trusted_identity_unit_family(variant.raw_unit),
                )
                indexed_variants.append(cached)
                ref = (item_index, variant_index)
                if cached.article_key:
                    exact_article_index[cached.article_key].append(ref)
                canonical_matcher_article = _matcher_article_key(item.article)
                if canonical_matcher_article:
                    matcher_article_item_ids[canonical_matcher_article].add(item.item_id)
                if cached.matcher_article_key:
                    matcher_article_item_ids[cached.matcher_article_key].add(item.item_id)
                if cached.exact_name_key and cached.unit_family:
                    exact_name_unit_index[(cached.exact_name_key, cached.unit_family)].append(ref)
                    loose_key = _loose_name_collision_key(variant.item_name)
                    if loose_key:
                        loose_name_unit_item_ids[(loose_key, cached.unit_family)].add(item.item_id)
                model_key = normalize_exact_source_name(variant.characteristic)
                manufacturer_key = normalize_exact_source_name(manufacturer)
                if model_key and manufacturer_key and cached.unit_family:
                    structured_identity_index[(manufacturer_key, model_key, cached.unit_family)].append(ref)
                if (
                    cached.normalized_name_signature
                    and cached.normalized_unit_family
                    and item.provenance_valid
                    and not item.integrity_conflicts
                    and variant.provenance_valid
                ):
                    normalized_name_unit_index[(cached.normalized_name_signature, cached.normalized_unit_family)].append(ref)
            indexed_items.append(_IndexedItem(
                item=item,
                searchable_variants=variants,
                indexed_variants=tuple(indexed_variants),
                selected_price_event=_selected_price_event(item.events),
            ))
        item_sort_key = lambda ref: (
            indexed_items[ref[0]].item.item_id,
            indexed_items[ref[0]].indexed_variants[ref[1]].variant.first_source_row,
            indexed_items[ref[0]].indexed_variants[ref[1]].variant.variant_id,
        )
        return _Projection(
            snapshot.version,
            tuple(indexed_items),
            MappingProxyType({key: tuple(sorted(refs, key=item_sort_key)) for key, refs in exact_article_index.items()}),
            MappingProxyType({key: frozenset(item_ids) for key, item_ids in matcher_article_item_ids.items()}),
            MappingProxyType({key: tuple(sorted(refs, key=item_sort_key)) for key, refs in exact_name_unit_index.items()}),
            MappingProxyType({key: frozenset(item_ids) for key, item_ids in loose_name_unit_item_ids.items()}),
            MappingProxyType({key: tuple(sorted(refs, key=item_sort_key)) for key, refs in structured_identity_index.items()}),
            MappingProxyType({key: tuple(sorted(refs, key=item_sort_key)) for key, refs in normalized_name_unit_index.items()}),
        )

    def stats(self) -> SourcingProviderRuntimeState:
        try:
            projection = self._load_projection()
        except OneCHistoryReadError:
            return SourcingProviderRuntimeState(
                configured=True,
                reachable=False,
                item_count=0,
                catalog_version="unavailable",
                error="Активная история закупок недоступна",
            )
        if projection is None:
            return SourcingProviderRuntimeState(
                configured=True,
                reachable=False,
                item_count=0,
                catalog_version="unavailable",
                error="Активная история закупок отсутствует",
            )
        return SourcingProviderRuntimeState(
            configured=True,
            reachable=True,
            item_count=len(projection.items),
            catalog_version=projection.version,
        )

    def search(self, intent: ProductIntent, *, limit: int = 20) -> list[Offer]:
        bounded = _bounded_limit(limit)
        if bounded == 0:
            return []
        try:
            projection = self._load_projection()
        except OneCHistoryReadError:
            return []
        if projection is None:
            return []
        offers, retrieved, _ = self._retrieve(projection, intent, bounded)
        return [
            self._annotate_currency_query(
                intent,
                self._annotate_unit_query(intent, intent, offer, candidate),
            )
            for offer, candidate in zip(offers, retrieved)
        ]

    def manual_search(self, intent: ProductIntent, query: str, *, limit: int = 20) -> list[dict[str, object]]:
        """Search the cached local snapshot for one user-selected history item.

        This is a discovery API only. It does not change automatic retrieval,
        persist results, or grant confirmation authority.
        """
        bounded = max(0, min(int(limit), 20))
        query = str(query or "").strip()[:200]
        query_key = normalize_product_search_text(query)
        if len(query_key) < 2 or bounded == 0:
            return []
        try:
            projection = self._load_projection()
        except OneCHistoryReadError:
            return []
        if projection is None:
            return []
        compact_query = _manual_search_key(query_key)
        source_family = normalize_unit_family(intent.unit)
        ranked: list[tuple[tuple[int, float, str, int, str], dict[str, object]]] = []
        for indexed in projection.items:
            event = indexed.selected_price_event
            candidate_raw_unit = event.raw_unit if event is not None else indexed.item.raw_unit
            candidate_family = normalize_unit_family(candidate_raw_unit)
            unit_comparability = _unit_basis_comparability(
                intent.unit, indexed.indexed_variants[0].variant.raw_unit, candidate_raw_unit,
            )
            unit_compatible = unit_comparability["status"] in {"exact", "equivalent"}
            if source_family and candidate_family and source_family != candidate_family:
                continue
            best: tuple[float, OneCHistoryVariant] | None = None
            for cached in indexed.indexed_variants:
                variant = cached.variant
                fields = (
                    variant.item_name,
                    variant.article or indexed.item.article,
                    variant.manufacturer or indexed.item.manufacturer,
                    variant.characteristic or indexed.item.characteristic,
                    indexed.item.source_item_code,
                )
                score = 0.0
                for field in fields:
                    field_key = normalize_product_search_text(field)
                    if not field_key:
                        continue
                    field_compact = _manual_search_key(field_key)
                    if field_key == query_key:
                        score = max(score, 1000.0)
                    elif compact_query and field_compact == compact_query:
                        score = max(score, 950.0)
                    elif query_key in field_key or field_key in query_key:
                        score = max(score, 760.0 + min(len(query_key), len(field_key)) / 100.0)
                    elif compact_query and (compact_query in field_compact or field_compact in compact_query):
                        score = max(score, 720.0 + min(len(compact_query), len(field_compact)) / 100.0)
                    score = max(score, float(fuzz.WRatio(query_key, field_key)))
                    if compact_query and field_compact:
                        score = max(score, float(fuzz.WRatio(compact_query, field_compact)) * 0.92)
                if best is None or score > best[0] or (
                    score == best[0]
                    and (variant.first_source_row, variant.variant_id)
                    < (best[1].first_source_row, best[1].variant_id)
                ):
                    best = (score, variant)
            if best is None or best[0] < 42.0:
                continue
            score, variant = best
            unit_comparability = _unit_basis_comparability(
                intent.unit, variant.raw_unit, event.raw_unit if event is not None else variant.raw_unit,
            )
            unit_compatible = unit_comparability["status"] in {"exact", "equivalent"}
            retrieved = _RetrievedItem(
                indexed, variant, score, HistoryRetrievalClassification.MANUAL_HISTORY_SEARCH,
            )
            offer = self._annotate_currency_query(
                intent,
                self._annotate_unit_query(intent, intent, self._to_offer(projection, retrieved), retrieved),
            )
            match = self.matcher.match(intent, [offer])[0]
            identity_integrity_valid = bool(
                indexed.item.provenance_valid
                and not indexed.item.integrity_conflicts
                and variant.provenance_valid
                and event is not None
                and event.item_id == indexed.item.item_id
            )
            integrity_valid = bool(
                identity_integrity_valid
                and _history_price_source_eligible(event)
                and _unit_basis_comparability(intent.unit, variant.raw_unit, event.raw_unit)["status"] in {"exact", "equivalent"}
                and _currency_query_match(intent, event.currency_code) is not False
                and not _later_event_requires_review(indexed.item.events, event)
            )
            offer = offer.model_copy(update={
                "data_provenance": {
                    **offer.data_provenance,
                    "manual_integrity_valid": integrity_valid,
                    "manual_identity_integrity_valid": identity_integrity_valid,
                },
            })
            result = {
                "offer": offer,
                "match": match,
                "variant_id": variant.variant_id,
                "unit_compatible": unit_compatible,
                "unit_comparability": unit_comparability["status"],
                "unit_comparability_basis": unit_comparability["basis"],
                "integrity_valid": integrity_valid,
                "display_score": score,
            }
            key = (
                -int(unit_compatible), -score, indexed.item.item_id,
                variant.first_source_row, variant.variant_id,
            )
            ranked.append((key, result))
        ranked.sort(key=lambda item: item[0])
        return [item[1] for item in ranked[:bounded]]

    def materialize_manual_ref(
        self, intent: ProductIntent, *, history_item_id: str, variant_id: str,
    ) -> dict[str, object] | None:
        """Rematerialize one exact item/variant from the current cached snapshot."""
        if not isinstance(history_item_id, str) or not history_item_id or len(history_item_id) > 180:
            return None
        if not isinstance(variant_id, str) or not variant_id or len(variant_id) > 180:
            return None
        try:
            projection = self._load_projection()
        except OneCHistoryReadError:
            return None
        if projection is None:
            return None
        indexed = next((item for item in projection.items if item.item.item_id == history_item_id), None)
        if indexed is None:
            return None
        variant = next((item.variant for item in indexed.indexed_variants if item.variant.variant_id == variant_id), None)
        if variant is None:
            return None
        return self._materialize_variant(intent, projection, indexed, variant)

    def materialize_displayed_history(
        self,
        intent: ProductIntent,
        *,
        history_item_id: str,
        title: str,
        article: str = "",
        manufacturer: str = "",
        characteristic: str = "",
    ) -> dict[str, object] | None:
        """Rematerialize a displayed record from identity fields only.

        The client never supplies price, provenance or evidence. The server
        resolves exactly one matching variant inside the pinned snapshot;
        ambiguity fails closed.
        """
        if not isinstance(history_item_id, str) or not history_item_id or len(history_item_id) > 180:
            return None
        if not isinstance(title, str) or not title.strip() or len(title) > 500:
            return None
        wanted_title = normalize_product_search_text(title)
        wanted_article = normalize_product_search_text(article)
        wanted_manufacturer = normalize_product_search_text(manufacturer)
        wanted_characteristic = normalize_product_search_text(characteristic)
        try:
            projection = self._load_projection()
        except OneCHistoryReadError:
            return None
        if projection is None:
            return None
        indexed = next((item for item in projection.items if item.item.item_id == history_item_id), None)
        if indexed is None:
            return None
        matches = []
        for cached in indexed.indexed_variants:
            variant = cached.variant
            if normalize_product_search_text(variant.item_name) != wanted_title:
                continue
            if wanted_article and normalize_product_search_text(variant.article or indexed.item.article) != wanted_article:
                continue
            if wanted_manufacturer and normalize_product_search_text(variant.manufacturer or indexed.item.manufacturer) != wanted_manufacturer:
                continue
            if wanted_characteristic and normalize_product_search_text(variant.characteristic or indexed.item.characteristic) != wanted_characteristic:
                continue
            matches.append(variant)
        if len(matches) != 1:
            return None
        return self._materialize_variant(intent, projection, indexed, matches[0])

    def _materialize_variant(
        self, intent: ProductIntent, projection: _Projection, indexed: _IndexedItem, variant: OneCHistoryVariant,
    ) -> dict[str, object]:
        retrieved = _RetrievedItem(
            indexed, variant, 0.0, HistoryRetrievalClassification.MANUAL_HISTORY_SEARCH,
        )
        event = indexed.selected_price_event
        unit_comparability = _unit_basis_comparability(intent.unit, variant.raw_unit, event.raw_unit if event else variant.raw_unit)
        offer = self._annotate_currency_query(
            intent,
            self._annotate_unit_query(intent, intent, self._to_offer(projection, retrieved), retrieved),
        )
        match = self.matcher.match(intent, [offer])[0]
        identity_integrity_valid = bool(
            indexed.item.provenance_valid
            and not indexed.item.integrity_conflicts
            and variant.provenance_valid
            and event is not None
            and event.item_id == indexed.item.item_id
        )
        integrity_valid = bool(
            identity_integrity_valid
            and _history_price_source_eligible(event)
            and unit_comparability["status"] in {"exact", "equivalent"}
            and _currency_query_match(intent, event.currency_code) is not False
            and not _later_event_requires_review(indexed.item.events, event)
        )
        offer = offer.model_copy(update={
            "data_provenance": {
                **offer.data_provenance,
                "manual_integrity_valid": integrity_valid,
                "manual_identity_integrity_valid": identity_integrity_valid,
            },
        })
        return {
            "offer": offer,
            "match": match,
            "variant_id": variant.variant_id,
            "unit_compatible": unit_comparability["status"] in {"exact", "equivalent"},
            "unit_comparability": unit_comparability["status"],
            "unit_comparability_basis": unit_comparability["basis"],
            "integrity_valid": integrity_valid,
        }

    def lookup(
        self,
        intent: ProductIntent,
        *,
        source_intent: ProductIntent | None = None,
        limit: int = 20,
    ) -> HistoryLookupResult:
        """Retrieve with the resolved intent and prove SAFE only from source-owned evidence."""

        source_intent = source_intent or intent
        bounded = _bounded_limit(limit)
        if bounded == 0:
            return HistoryLookupResult(HistoryMatchOutcome.NO_MATCH, True, reason_code="limit_zero")
        try:
            projection = self._load_projection()
        except OneCHistoryReadError:
            return HistoryLookupResult(
                HistoryMatchOutcome.NO_MATCH, False, reason_code="history_unavailable",
            )
        if projection is None:
            return HistoryLookupResult(
                HistoryMatchOutcome.NO_MATCH, False, reason_code="history_unavailable",
            )
        source_article_key = normalize_product_search_text(source_intent.article)
        exact_name_key = normalize_exact_source_name(source_intent.normalized_name)
        source_unit_family = normalize_unit_family(source_intent.unit)
        retrieval_classification = HistoryRetrievalClassification.FUZZY
        indexed_refs: tuple[tuple[int, int], ...] = ()
        if source_article_key:
            indexed_refs = projection.exact_article_index.get(source_article_key, ())
            if indexed_refs:
                retrieval_classification = HistoryRetrievalClassification.EXACT_ARTICLE
        elif exact_name_key and source_unit_family:
            indexed_refs = projection.exact_name_unit_index.get((exact_name_key, source_unit_family), ())
            if indexed_refs:
                retrieval_classification = HistoryRetrievalClassification.EXACT_NAME_UNIT
            else:
                source_identity_family = _trusted_identity_unit_family(source_intent.unit)
                source_signature = history_name_signature(source_intent.normalized_name)
                if source_signature and source_identity_family:
                    indexed_refs = projection.normalized_name_unit_index.get(
                        (source_signature, source_identity_family),
                    )
                    if indexed_refs:
                        retrieval_classification = HistoryRetrievalClassification.NORMALIZED_NAME_UNIT
                if not indexed_refs:
                    manufacturer_key = normalize_exact_source_name(source_intent.manufacturer)
                    model_key = normalize_exact_source_name(source_intent.model)
                    if manufacturer_key and model_key:
                        indexed_refs = projection.structured_identity_index.get(
                            (manufacturer_key, model_key, source_unit_family),
                        )
                        if indexed_refs:
                            retrieval_classification = HistoryRetrievalClassification.STRUCTURED

        if indexed_refs:
            retrieved, top_score_tie_count = self._retrieve_indexed(
                projection,
                indexed_refs,
                retrieval_classification,
                bounded,
                source_intent,
            )
            offers = [self._to_offer(projection, candidate) for candidate in retrieved]
        else:
            offers, retrieved, top_score_tie_count = self._retrieve(projection, intent, bounded, source_intent)
        offers = [
            self._annotate_unit_query(source_intent, intent, offer, candidate)
            for offer, candidate in zip(offers, retrieved)
        ]
        offers = [
            self._annotate_currency_query(intent, offer, source_intent=source_intent)
            for offer in offers
        ]
        if not offers:
            return HistoryLookupResult(
                HistoryMatchOutcome.NO_MATCH, True, reason_code="no_candidates",
                catalog_version=projection.version,
            )
        matches = self.matcher.match(intent, offers)
        source_matches = self.matcher.match(source_intent, offers)
        match_by_offer = {match.offer.offer_id: match for match in matches}
        source_match_by_offer = {match.offer.offer_id: match for match in source_matches}

        if retrieval_classification == HistoryRetrievalClassification.NORMALIZED_NAME_UNIT:
            # This class grants review evidence only.  Its label and ordering
            # depend on source-owned fields, never on an AI-resolved intent.
            matches = source_matches
            return HistoryLookupResult(
                HistoryMatchOutcome.REVIEW,
                True,
                candidates=tuple(offers),
                match_results=tuple(matches),
                reason_code=(
                    "ambiguous_normalized_name_identity"
                    if top_score_tie_count > 1
                    else "normalized_name_unit_requires_review"
                ),
                catalog_version=projection.version,
            )

        # A source-owned article is authoritative: if present, no name-only path
        # may rescue an article mismatch or unresolved strict article match.
        if source_article_key:
            if retrieval_classification != HistoryRetrievalClassification.EXACT_ARTICLE:
                return HistoryLookupResult(
                    HistoryMatchOutcome.REVIEW,
                    True,
                    candidates=tuple(offers),
                    match_results=tuple(matches),
                    reason_code="source_article_not_found",
                    catalog_version=projection.version,
                )
            deterministic_matches = [match for match in matches if match.decision == MatchDecision.MATCH]
            if len(deterministic_matches) != 1:
                return HistoryLookupResult(
                    HistoryMatchOutcome.REVIEW,
                    True,
                    candidates=tuple(offers),
                    match_results=tuple(matches),
                    reason_code="ambiguous_or_non_strict_evidence",
                    catalog_version=projection.version,
                )
            selected = deterministic_matches[0]
            selected_retrieval = next(
                (candidate for candidate in retrieved if candidate.indexed.item.item_id == selected.offer.source_item_id),
                None,
            )
            source_match = source_match_by_offer.get(selected.offer.offer_id)
            if (
                source_match is None
                or not self._safe_match(
                    source_intent,
                    source_match,
                    selected_retrieval,
                    top_score_tie_count=top_score_tie_count,
                    projection=projection,
                )
                or not self._safe_match(
                    intent,
                    selected,
                    selected_retrieval,
                    top_score_tie_count=top_score_tie_count,
                    projection=projection,
                )
            ):
                return HistoryLookupResult(
                    HistoryMatchOutcome.REVIEW,
                    True,
                    candidates=tuple(offers),
                    match_results=tuple(matches),
                    reason_code="history_requires_review",
                    catalog_version=projection.version,
                )
            return HistoryLookupResult(
                HistoryMatchOutcome.SAFE_MATCH,
                True,
                selected_offer=selected.offer,
                candidates=tuple(offers),
                match_results=tuple(matches),
                reason_code="unique_deterministic_historical_evidence",
                safe_basis=HistorySafeMatchBasis.EXACT_ARTICLE,
                catalog_version=projection.version,
            )

        if retrieval_classification != HistoryRetrievalClassification.EXACT_NAME_UNIT:
            reason = (
                "structured_identity_requires_review"
                if retrieval_classification == HistoryRetrievalClassification.STRUCTURED
                else "fuzzy_candidates_require_review"
            )
            return HistoryLookupResult(
                HistoryMatchOutcome.REVIEW,
                True,
                candidates=tuple(offers),
                match_results=tuple(matches),
                reason_code=reason,
                catalog_version=projection.version,
            )

        strict_refs = projection.exact_name_unit_index.get((exact_name_key, source_unit_family), ())
        strict_item_ids = {
            projection.items[item_index].item.item_id
            for item_index, _variant_index in strict_refs
        }
        loose_name_key = _loose_name_collision_key(source_intent.normalized_name)
        loose_ids = projection.loose_name_unit_item_ids.get((loose_name_key, source_unit_family), frozenset())
        loose_collision = bool(loose_ids - strict_item_ids) if loose_name_key and source_unit_family else False

        if len(strict_item_ids) != 1 or loose_collision:
            return HistoryLookupResult(
                HistoryMatchOutcome.REVIEW,
                True,
                candidates=tuple(offers),
                match_results=tuple(matches),
                reason_code=(
                    "ambiguous_exact_name_identity"
                    if len(strict_item_ids) != 1
                    else "loose_name_collision_requires_review"
                ),
                catalog_version=projection.version,
            )
        selected_retrieval = next(
            candidate for candidate in retrieved
            if candidate.indexed.item.item_id in strict_item_ids
        )
        selected = match_by_offer.get(f"one_c_history:{selected_retrieval.indexed.item.item_id}")
        source_match = source_match_by_offer.get(f"one_c_history:{selected_retrieval.indexed.item.item_id}")
        if (
            selected is None
            or source_match is None
            or selected.decision not in {MatchDecision.MATCH, MatchDecision.LIKELY_MATCH}
            or source_match.decision not in {MatchDecision.MATCH, MatchDecision.LIKELY_MATCH}
            or not self._safe_name_match(
                source_intent,
                intent,
                selected,
                source_match,
                selected_retrieval,
                top_score_tie_count=top_score_tie_count,
                projection=projection,
                strict_item_ids=strict_item_ids,
                loose_collision=loose_collision,
            )
        ):
            return HistoryLookupResult(
                HistoryMatchOutcome.REVIEW,
                True,
                candidates=tuple(offers),
                match_results=tuple(matches),
                reason_code="history_requires_review",
                catalog_version=projection.version,
            )
        return HistoryLookupResult(
            HistoryMatchOutcome.SAFE_MATCH,
            True,
            selected_offer=selected.offer,
            candidates=tuple(offers),
            match_results=tuple(matches),
            reason_code="unique_exact_source_name_unit_evidence",
            safe_basis=HistorySafeMatchBasis.EXACT_SOURCE_NAME_UNIT,
            catalog_version=projection.version,
        )

    @staticmethod
    def _retrieve_indexed(
        projection: _Projection,
        refs: tuple[tuple[int, int], ...],
        classification: HistoryRetrievalClassification,
        limit: int,
        source: ProductIntent,
    ) -> tuple[list[_RetrievedItem], int]:
        by_item: dict[str, _RetrievedItem] = {}
        for item_index, variant_index in refs:
            indexed = projection.items[item_index]
            variant = indexed.indexed_variants[variant_index].variant
            by_item.setdefault(
                indexed.item.item_id,
                _RetrievedItem(indexed, variant, 1000.0, classification),
            )
        # Rank before the display cap, but retain the full ambiguity count.
        # Otherwise a few obsolete records can hide all usable purchase cards.
        source_unit = normalize_unit_family(source.unit)
        name = normalize_exact_source_name(source.normalized_name)
        requested = technical_markers(f"{source.normalized_name} {source.model}")

        def display_order(candidate: _RetrievedItem):
            indexed, variant = candidate.indexed, candidate.variant
            event = indexed.selected_price_event
            markers = technical_markers(f"{variant.item_name} {variant.characteristic}") if requested else {}
            conflict = any(key in markers and markers[key] != value for key, value in requested.items())
            wrong_unit = source_unit and source_unit != normalize_unit_family(variant.raw_unit)
            usable = (
                event is not None and _history_price_source_eligible(event)
                and not indexed.item.integrity_conflicts and indexed.item.provenance_valid
                and variant.provenance_valid and _valid_purchase_date(event.document_date) is not None
                and not _later_event_requires_review(indexed.item.events, event)
            )
            return (conflict, bool(wrong_unit), not usable, name != normalize_exact_source_name(variant.item_name),
                    indexed.item.item_id, variant.first_source_row, variant.variant_id)

        candidates = sorted(by_item.values(), key=display_order)
        return candidates[:limit], len(candidates)

    def _retrieve(
        self,
        projection: _Projection,
        intent: ProductIntent,
        limit: int,
        source_intent: ProductIntent | None = None,
    ) -> tuple[list[Offer], list[_RetrievedItem], int]:
        queries = _intent_queries(intent)
        if not queries or limit <= 0:
            return [], [], 0
        retrieved: list[_RetrievedItem] = []
        top_score = -1.0
        top_score_tie_count = 0
        source = source_intent or intent
        requested = technical_markers(f"{source.normalized_name} {source.model}")
        requested_family = normalize_unit_family(source.unit)
        for indexed in projection.items:
            variant, score = _best_variant(indexed, intent, queries, requested, requested_family)
            if score < _MIN_FUZZY_SCORE:
                continue
            if score > top_score:
                top_score = score
                top_score_tie_count = 1
            elif score == top_score:
                top_score_tie_count += 1
            candidate = _RetrievedItem(indexed, variant, score)
            candidate_key = (
                -candidate.score,
                candidate.indexed.item.item_id,
                candidate.variant.first_source_row,
                candidate.variant.variant_id,
            )
            if len(retrieved) < limit:
                retrieved.append(candidate)
                retrieved.sort(key=lambda item: (
                    -item.score,
                    item.indexed.item.item_id,
                    item.variant.first_source_row,
                    item.variant.variant_id,
                ))
            elif candidate_key < (
                -retrieved[-1].score,
                retrieved[-1].indexed.item.item_id,
                retrieved[-1].variant.first_source_row,
                retrieved[-1].variant.variant_id,
            ):
                retrieved[-1] = candidate
                retrieved.sort(key=lambda item: (
                    -item.score,
                    item.indexed.item.item_id,
                    item.variant.first_source_row,
                    item.variant.variant_id,
                ))
        return [self._to_offer(projection, candidate) for candidate in retrieved], retrieved, top_score_tie_count

    @staticmethod
    def _to_offer(projection: _Projection, candidate: _RetrievedItem) -> Offer:
        item = candidate.indexed.item
        variant = candidate.variant
        event = candidate.indexed.selected_price_event
        article = variant.article or item.article
        manufacturer = variant.manufacturer or item.manufacturer
        characteristic = variant.characteristic or item.characteristic
        raw_unit = event.raw_unit if event is not None else (variant.raw_unit or item.raw_unit)
        unit_family = normalize_unit_family(raw_unit)
        selected_price = event.effective_unit_price_gross if event is not None else None
        later_event_requires_review = _later_event_requires_review(item.events, event)
        event_operation_confirmed = event is None or _history_price_source_eligible(event)
        offer_price = (
            selected_price
            if not later_event_requires_review
            and event_operation_confirmed
            and (selected_price is None or (selected_price.is_finite() and selected_price >= 0))
            else None
        )
        latest_event = max(item.events, key=_event_sort_key, default=None)
        currency_event = event or latest_event
        currency, currency_basis = _effective_history_currency(currency_event)
        counterparty, counterparty_truncated = _bounded_display_text(
            event.counterparty if event is not None else "", _COUNTERPARTY_DISPLAY_MAX_BYTES,
        )
        warehouse, warehouse_truncated = _bounded_display_text(
            event.warehouse if event is not None else "", _WAREHOUSE_DISPLAY_MAX_BYTES,
        )
        provenance = {
            "source": "one_c_history",
            "source_kind": "historical_purchase",
            "snapshot_version": projection.version,
            "history_item_id": item.item_id,
            "source_item_code": item.source_item_code or None,
            "identity_quality": item.identity_quality,
            "group_number": item.group_number,
            "selected_event_id": event.event_id if event is not None else None,
            "purchase_date": event.document_date if event is not None else None,
            "document_type": event.document_type if event is not None else "",
            "document_reference": event.document_reference if event is not None else "",
            "latest_document_reference": latest_event.document_reference if latest_event is not None else "",
            "document_stable_reference": latest_event.document_stable_reference if latest_event is not None else "",
            "document_line_number": latest_event.document_line_number if latest_event is not None else "",
            "document_identity_status": latest_event.document_identity_status if latest_event is not None else "legacy_unverified",
            "document_identity_basis": latest_event.document_identity_basis if latest_event is not None else "",
            "document_identity_key_sha256": latest_event.document_identity_key_sha256 if latest_event is not None else "",
            "document_identity_conflict_fields": latest_event.document_identity_conflict_fields if latest_event is not None else (),
            "document_identity_related_source_rows": latest_event.document_identity_related_source_rows if latest_event is not None else (),
            "document_identity_related_source_count": latest_event.document_identity_related_source_count if latest_event is not None else 0,
            "selected_document_identity_status": event.document_identity_status if event is not None else "unselected",
            "operation_kind": event.operation_kind if event is not None else "",
            "operation_status": event.operation_status if event is not None else "",
            "operation_basis": event.operation_basis if event is not None else "",
            "counterparty": counterparty,
            "warehouse": warehouse,
            "purchased_quantity": event.quantity if event is not None else None,
            "historical_quantity": event.quantity if event is not None else None,
            "raw_unit": raw_unit,
            "historical_price_unit": raw_unit,
            "historical_unit_price_basis": "per_one_raw_unit" if event is not None and raw_unit else "unknown",
            "price_basis": event.price_basis if event is not None else "",
            "tax_basis_status": event.tax_basis_status if event is not None else "unknown",
            "tax_basis": event.tax_basis if event is not None else "unknown",
            "tax_basis_classification_basis": event.tax_basis_basis if event is not None else "",
            "reported_unit_price_header": event.reported_unit_price_header if event is not None else None,
            "amount_header": event.amount_header if event is not None else None,
            "vat_rate_source_value": event.vat_rate_source_value if event is not None else None,
            "vat_rate_header": event.vat_rate_header if event is not None else None,
            "tax_basis_evidence": event.tax_basis_evidence if event is not None else (),
            "reported_unit_price_gross": event.reported_unit_price_gross if event is not None else None,
            "effective_unit_price_gross": selected_price,
            "offer_price_suppressed": selected_price is not None and offer_price is None,
            "later_event_requires_review": later_event_requires_review,
            "latest_event_id": latest_event.event_id if latest_event is not None else None,
            "latest_event_source_row": latest_event.source_row if latest_event is not None else None,
            "latest_operation_kind": latest_event.operation_kind if latest_event is not None else "",
            "latest_operation_status": latest_event.operation_status if latest_event is not None else "",
            "latest_operation_basis": latest_event.operation_basis if latest_event is not None else "",
            "price_suppressed_by_later_event": later_event_requires_review,
            "currency_basis": currency_basis,
            "currency_default_applied": currency_basis == "company_default",
            "currency_status": currency_event.currency_status if currency_event is not None else "missing",
            "currency_code": currency_event.currency_code if currency_event is not None else "",
            "currency_classification_basis": currency_event.currency_basis if currency_event is not None else "no_currency_evidence",
            "currency_source_value": currency_event.currency_source_value if currency_event is not None else None,
            "group_currency_source_value": currency_event.group_currency_source_value if currency_event is not None else None,
            "currency_evidence": currency_event.currency_evidence if currency_event is not None else (),
            "unit_family": unit_family,
        }
        if counterparty_truncated:
            provenance["counterparty_truncated"] = True
        if warehouse_truncated:
            provenance["warehouse_truncated"] = True
        if candidate.classification == HistoryRetrievalClassification.NORMALIZED_NAME_UNIT:
            provenance["normalizer_revision"] = HISTORY_IDENTITY_NORMALIZER_REVISION
            provenance["normalized_name_signature"] = history_name_signature_digest(variant.item_name)
        attributes = {}
        if characteristic:
            attributes["characteristic"] = characteristic
        if unit_family:
            attributes["unit_family"] = unit_family
        if currency:
            attributes["currency"] = currency
        return Offer(
            offer_id=f"one_c_history:{item.item_id}",
            provider="one_c_history",
            source_item_id=item.item_id,
            title=variant.item_name,
            article=article,
            manufacturer=manufacturer,
            brand="",
            price=offer_price,
            currency=currency,
            price_unit=raw_unit,
            availability=None,
            availability_text="Текущая доступность неизвестна; это историческая закупка.",
            url="",
            attributes=attributes,
            retrieved_at=datetime.now(timezone.utc),
            data_provenance=provenance,
            history_retrieval_classification=candidate.classification,
        )

    @staticmethod
    def _annotate_currency_query(
        intent: ProductIntent,
        offer: Offer,
        *,
        source_intent: ProductIntent | None = None,
    ) -> Offer:
        checks = [_currency_query_match(intent, offer.currency)]
        if source_intent is not None:
            checks.append(_currency_query_match(source_intent, offer.currency))
        match_state = False if False in checks else (True if True in checks else None)
        return offer.model_copy(update={
            "data_provenance": {
                **offer.data_provenance,
                "currency_query_match": match_state,
            },
        })

    @staticmethod
    def _annotate_unit_query(
        source_intent: ProductIntent,
        resolved_intent: ProductIntent,
        offer: Offer,
        candidate: _RetrievedItem,
    ) -> Offer:
        event = candidate.indexed.selected_price_event
        event_unit = event.raw_unit if event is not None else candidate.variant.raw_unit
        source_comparability = _unit_basis_comparability(
            source_intent.unit, candidate.variant.raw_unit, event_unit,
        )
        resolved_comparability = _unit_basis_comparability(
            resolved_intent.unit, candidate.variant.raw_unit, event_unit,
        )
        combined = _combine_unit_comparabilities(source_comparability, resolved_comparability)
        provenance = {
            **offer.data_provenance,
            "source_unit": source_intent.unit or None,
            "requested_unit": source_intent.unit or None,
            "requested_quantity": source_intent.quantity or None,
            "resolved_unit": resolved_intent.unit or None,
            "historical_variant_unit": candidate.variant.raw_unit or None,
            "historical_price_unit": event_unit or None,
            "unit_comparability": combined["status"],
            "unit_comparability_basis": combined["basis"],
            "unit_comparability_evidence": combined["evidence"],
            "source_unit_comparability": source_comparability["status"],
            "resolved_unit_comparability": resolved_comparability["status"],
        }
        safe_unit_status = combined["status"] in {"exact", "equivalent"}
        unit_price_suppressed = offer.price is not None and not safe_unit_status
        provenance["offer_price_suppressed"] = bool(
            provenance.get("offer_price_suppressed") or unit_price_suppressed
        )
        provenance["unit_price_suppressed"] = unit_price_suppressed
        return offer.model_copy(update={
            "price": offer.price if safe_unit_status else None,
            "data_provenance": provenance,
        })

    @staticmethod
    def _safe_match(
        intent: ProductIntent,
        match: MatchResult,
        retrieved: _RetrievedItem | None,
        *,
        top_score_tie_count: int,
        projection: _Projection,
    ) -> bool:
        if retrieved is None or match.decision != MatchDecision.MATCH:
            return False
        if match.conflicting_attributes or match.missing_attributes:
            return False
        offer = match.offer
        provenance = offer.data_provenance
        item = retrieved.indexed.item
        event = retrieved.indexed.selected_price_event
        if item.integrity_conflicts:
            return False
        expected_provenance = {
            "source": "one_c_history",
            "source_kind": "historical_purchase",
            "snapshot_version": projection.version,
            "history_item_id": item.item_id,
        }
        if any(provenance.get(key) != value for key, value in expected_provenance.items()):
            return False
        if (
            event is None
            or not item.provenance_valid
            or not retrieved.variant.provenance_valid
            or not event.provenance_valid
            or _later_event_requires_review(item.events, event)
        ):
            return False
        if provenance.get("selected_event_id") != event.event_id or event.item_id != item.item_id:
            return False
        if provenance.get("effective_unit_price_gross") != event.effective_unit_price_gross:
            return False
        if not _history_price_source_eligible(event) or offer.price is None:
            return False
        if provenance.get("unit_comparability") not in {"exact", "equivalent"}:
            return False
        if _currency_query_match(intent, event.currency_code) is False:
            return False
        if _valid_purchase_date(event.document_date) is None:
            return False
        unit_comparability = _unit_basis_comparability(
            intent.unit, retrieved.variant.raw_unit, event.raw_unit,
        )
        if unit_comparability["status"] not in {"exact", "equivalent"}:
            return False
        intent_article = normalize_product_search_text(intent.article)
        offer_article = normalize_product_search_text(offer.article)
        if not intent_article or intent_article != offer_article:
            return False
        # The existing matcher intentionally normalizes punctuation in articles.
        # Treat its broader equivalences as ambiguity, never as a source merge.
        matcher_key = _matcher_article_key(intent.article)
        matching_items = len(projection.matcher_article_item_ids.get(matcher_key, ())) if matcher_key else 0
        if matching_items != 1 or top_score_tie_count != 1:
            return False
        if not ("article" in match.matched_attributes):
            return False
        return True

    @staticmethod
    def _safe_name_match(
        source_intent: ProductIntent,
        resolved_intent: ProductIntent,
        resolved_match: MatchResult,
        source_match: MatchResult,
        retrieved: _RetrievedItem,
        *,
        top_score_tie_count: int,
        projection: _Projection,
        strict_item_ids: set[str],
        loose_collision: bool,
    ) -> bool:
        if top_score_tie_count != 1 or loose_collision or len(strict_item_ids) != 1:
            return False
        if resolved_match.conflicting_attributes or resolved_match.missing_attributes:
            return False
        if source_match.conflicting_attributes or source_match.missing_attributes:
            return False
        item = retrieved.indexed.item
        variant = retrieved.variant
        event = retrieved.indexed.selected_price_event
        if (
            item.integrity_conflicts
            or not item.provenance_valid
            or not variant.provenance_valid
            or event is None
            or not event.provenance_valid
            or not _history_price_source_eligible(event)
            or _currency_query_match(source_intent, event.currency_code) is False
            or _currency_query_match(resolved_intent, event.currency_code) is False
            or _later_event_requires_review(item.events, event)
            or resolved_match.offer.price is None
            or resolved_match.offer.price != event.effective_unit_price_gross
            or resolved_match.offer.provider != "one_c_history"
            or resolved_match.offer.source_item_id != item.item_id
            or normalize_exact_source_name(resolved_match.offer.title)
            != normalize_exact_source_name(source_intent.normalized_name)
            or event.item_id != item.item_id
            or _valid_purchase_date(event.document_date) is None
        ):
            return False
        expected_provenance = {
            "source": "one_c_history",
            "source_kind": "historical_purchase",
            "snapshot_version": projection.version,
            "history_item_id": item.item_id,
            "selected_event_id": event.event_id,
            "effective_unit_price_gross": event.effective_unit_price_gross,
            "unit_family": normalize_unit_family(event.raw_unit),
        }
        if any(resolved_match.offer.data_provenance.get(key) != value for key, value in expected_provenance.items()):
            return False
        unit_comparability = _combine_unit_comparabilities(
            _unit_basis_comparability(source_intent.unit, variant.raw_unit, event.raw_unit),
            _unit_basis_comparability(resolved_intent.unit, variant.raw_unit, event.raw_unit),
        )
        if (
            unit_comparability["status"] not in {"exact", "equivalent"}
            or resolved_match.offer.data_provenance.get("unit_comparability") != unit_comparability["status"]
        ):
            return False

        # No source-owned required technical fact may be unresolved or AI-only.
        origins = source_intent.evidence.get("attribute_origins", {})
        if not isinstance(origins, dict):
            origins = {}
        if any(str(origins.get(key) or "").casefold() == "ai_inferred" for key in source_intent.required_attributes):
            return False

        if not OneCHistoryProvider._has_source_specificity(
            source_intent,
            source_match,
            variant,
        ):
            return False
        return True

    @staticmethod
    def _has_source_specificity(
        source_intent: ProductIntent,
        source_match: MatchResult,
        variant: OneCHistoryVariant,
    ) -> bool:
        source_model = normalize_exact_source_name(source_intent.model)
        candidate_models = {
            normalize_exact_source_name(value)
            for value in (variant.characteristic, variant.item_name, variant.article)
            if normalize_exact_source_name(value)
        }
        if source_model and source_model in candidate_models:
            return True
        source_manufacturer = normalize_exact_source_name(source_intent.manufacturer)
        if source_manufacturer and source_manufacturer == normalize_exact_source_name(variant.manufacturer):
            return True
        origins = source_intent.evidence.get("attribute_origins", {})
        if not isinstance(origins, dict):
            origins = {}
        source_required = {
            key for key in source_intent.required_attributes
            if str(origins.get(key) or "").casefold() != "ai_inferred"
        }
        if source_required and source_required.issubset(set(source_match.matched_attributes)):
            return True
        return bool(_SPECIFICATION_TOKEN_RE.search(normalize_exact_source_name(source_intent.normalized_name)))


__all__ = [
    "HistoryLookupResult",
    "HistoryMatchOutcome",
    "OneCHistoryProvider",
    "confirmed_supplier_purchases",
    "normalize_product_search_text",
    "normalize_exact_source_name",
]


def _trusted_identity_unit_family(raw_unit: object) -> str | None:
    # Import locally to keep the general 1C read model independent from the
    # tender parser while applying the same strict conversion contract.
    from averon_import.services.manual_tenders.parser import parse_unit_basis

    basis = parse_unit_basis(raw_unit)
    if basis.get("trusted") is not True or basis.get("dimension") in {"package", "set"}:
        return None
    return normalize_unit_family(raw_unit)


def _unit_basis_relation(left_unit: object, right_unit: object) -> dict[str, str]:
    def unit_key(value: object) -> str:
        text = unicodedata.normalize("NFKC", str(value or "")).casefold().replace("ё", "е")
        return " ".join(text.split()).rstrip(".")

    left_key = unit_key(left_unit)
    right_key = unit_key(right_unit)
    if not left_key or not right_key:
        return {"status": "unknown", "basis": "unit_value_missing"}

    # Use the existing strict unit grammar as a read-only evidence source.
    # This does not convert the historical price or alter other consumers.
    from averon_import.services.manual_tenders.parser import parse_unit_basis

    left_basis = parse_unit_basis(left_unit)
    right_basis = parse_unit_basis(right_unit)
    if left_basis.get("trusted") is not True or right_basis.get("trusted") is not True:
        return {"status": "unknown", "basis": "unit_scale_not_confirmed"}
    if left_key == right_key:
        return {"status": "exact", "basis": "identical_supported_unit_label"}
    left_dimension = left_basis.get("dimension")
    right_dimension = right_basis.get("dimension")
    if left_dimension != right_dimension:
        return {"status": "incompatible", "basis": "different_unit_dimensions"}
    if left_dimension in {"package", "set"}:
        return {"status": "unknown", "basis": "package_or_set_size_not_confirmed"}
    if (
        left_basis.get("basis") == right_basis.get("basis")
        and left_basis.get("scale") == right_basis.get("scale")
    ):
        return {"status": "equivalent", "basis": "same_dimension_and_unit_scale"}
    return {"status": "incompatible", "basis": "unit_price_scale_differs"}


def _unit_basis_comparability(
    requested_unit: object, variant_unit: object, event_unit: object,
) -> dict[str, object]:
    pairs = (
        ("requested_to_variant", requested_unit, variant_unit),
        ("requested_to_event", requested_unit, event_unit),
        ("variant_to_event", variant_unit, event_unit),
    )
    evidence = []
    relations = []
    for label, left, right in pairs:
        relation = _unit_basis_relation(left, right)
        relations.append(relation)
        evidence.append({
            "comparison": label,
            "left_unit": str(left or ""),
            "right_unit": str(right or ""),
            **relation,
        })
    statuses = {relation["status"] for relation in relations}
    if "incompatible" in statuses:
        status, basis = "incompatible", "unit_dimensions_or_price_scales_differ"
    elif "unknown" in statuses:
        status, basis = "unknown", "unit_equivalence_not_proven"
    elif statuses == {"exact"}:
        status, basis = "exact", "all_unit_labels_match"
    else:
        status, basis = "equivalent", "recognized_same_dimension_and_scale"
    return {"status": status, "basis": basis, "evidence": evidence}


def _combine_unit_comparabilities(*comparisons: dict[str, object]) -> dict[str, object]:
    statuses = {str(comparison.get("status") or "unknown") for comparison in comparisons}
    if "incompatible" in statuses:
        status, basis = "incompatible", "source_or_resolved_unit_has_different_price_scale"
    elif "unknown" in statuses or not statuses.issubset({"exact", "equivalent"}):
        status, basis = "unknown", "source_or_resolved_unit_equivalence_not_proven"
    elif statuses == {"exact"}:
        status, basis = "exact", "source_and_resolved_units_match_historical_basis"
    else:
        status, basis = "equivalent", "source_and_resolved_units_have_same_proven_scale"
    return {
        "status": status,
        "basis": basis,
        "evidence": [comparison.get("evidence", []) for comparison in comparisons],
    }
