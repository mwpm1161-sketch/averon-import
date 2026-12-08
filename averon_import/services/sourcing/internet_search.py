"""Offline-only composition for single-row internet sourcing."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
import os
import re
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from threading import RLock
from typing import Literal, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from averon_import.services.jobs import INTERNET_SOURCING, Job, stable_fingerprint
from averon_import.services.sourcing.matching import OfferMatcher
from averon_import.services.sourcing.models import MatchDecision, ProductIntent, ProductUnderstandingResult
from averon_import.services.sourcing.web_requirements import WebTechnicalValidator, build_web_intent
from averon_import.services.sourcing.providers.contracts import (
    ProviderAffinity,
    ProviderFailureCategory,
    ProviderSearchOutcome,
    ProviderSearchRequestIdentity,
    ProviderSearchState,
    ProviderSelection,
)
from averon_import.services.sourcing.providers.execution import (
    ProviderExecutionScope,
    ProviderRequestCounter,
    ProviderRunner,
)
from averon_import.services.sourcing.service import SourcingService
from averon_import.services.sourcing.web_content import (
    MAX_PAGES,
    WEB_PROVIDER,
    InvalidWebContent,
    WebCard,
    WebMatchDetails,
    page_cards,
    search_urls,
)
from averon_import.services.sourcing.internet_search_budget import (
    MAX_SEARCH_OPERATIONS_PER_JOB,
    SERVER_DAILY_SEARCH_OPERATION_CAP,
    PageAttemptBudget,
    PageAttemptLimitExceeded,
    SearchExecutionDisabled,
    SearchBudgetExceeded,
    SearchBudgetUnavailable,
    SearchOperationBudget,
)


class OfflineWebTransport(Protocol):
    def search_xml(self, query: str, *, before_request=None, before_send=None) -> bytes: ...
    def page_html(
        self, url: str, *, before_resolve=None, before_request=None, before_send=None,
    ) -> bytes: ...


MAX_SEARCH_QUERIES = 4
INITIAL_SEARCH_QUERIES = 2
INITIAL_PAGE_BUDGET = 12
MIN_SEARCH_CANDIDATES = 1
MAX_PAGE_DOWNLOAD_CONCURRENCY = 3
MAX_PUBLISHED_CARDS = 20
_MAX_QUERY_LENGTH = 400
_QUERY_IDENTIFIERS = frozenset({"article", "sku", "model", "mpn", "variant", "gtin", "@id"})


def _query_text(value: object) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, dict):
        if "value" not in value:
            return ""
        parts = [_query_text(value.get("value")), _query_text(value.get("unit"))]
        value = " ".join(part for part in parts if part)
    if not isinstance(value, (str, int, float, Decimal)):
        return ""
    text = " ".join(str(value).split())
    if (
        not text
        or len(text) > _MAX_QUERY_LENGTH
        or len(text.split()) > 40
        or any(ord(char) < 32 or ord(char) == 127 for char in text)
    ):
        return ""
    return text


def _assess_web_card(
    card: WebCard, intent: ProductIntent, source_conflicts: tuple[str, ...],
) -> WebCard:
    validator = WebTechnicalValidator(card.observation_conflicts, card.ambiguous_attributes)
    match = OfferMatcher(validator).match(intent, [card.offer()])[0]
    decision = match.decision
    if (source_conflicts or card.observation_conflicts) and decision != MatchDecision.REJECT:
        decision = MatchDecision.REVIEW
    return card.model_copy(update={
        "match": decision,
        "match_details": WebMatchDetails.from_match(match, source_conflicts, card.observation_conflicts),
    })


def _budget_outcome(category: ProviderFailureCategory) -> str:
    return {
        ProviderFailureCategory.AUTHENTICATION: "authentication",
        ProviderFailureCategory.RATE_LIMITED: "rate_limited",
        ProviderFailureCategory.UNAVAILABLE: "unavailable",
        ProviderFailureCategory.TIMEOUT: "timeout_unknown",
        ProviderFailureCategory.INVALID_RESPONSE: "invalid_response",
    }.get(category, "transport")


def _outcome_reason(outcome: ProviderSearchOutcome | None) -> str:
    if outcome is None or outcome.failure_category is None:
        return "source_error"
    return {
        ProviderFailureCategory.AUTHENTICATION: "api_authentication",
        ProviderFailureCategory.INVALID_RESPONSE: "invalid_response",
        ProviderFailureCategory.MISCONFIGURED: "misconfigured",
        ProviderFailureCategory.RATE_LIMITED: "provider_rate_limited",
        ProviderFailureCategory.TIMEOUT: "provider_timeout",
        ProviderFailureCategory.TRANSPORT: "source_error",
        ProviderFailureCategory.UNAVAILABLE: "provider_unavailable",
        ProviderFailureCategory.UNKNOWN: "source_error",
    }.get(outcome.failure_category, "source_error")


def _phrase_in(text: str, phrase: str) -> bool:
    normalized_text = " ".join(text.casefold().split())
    normalized_phrase = " ".join(phrase.casefold().split())
    return bool(normalized_phrase) and f" {normalized_phrase} " in f" {normalized_text} "


def _query_values(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str)]
    return []


def plan_web_search_queries(
    row: dict, intent: ProductIntent, *, proposed_queries: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Create bounded discovery queries while leaving the matching intent untouched."""
    name = _query_text(intent.normalized_name or row.get("name") or row.get("title"))
    queries: list[str] = []
    seen: set[str] = set()

    def add(value: object) -> None:
        query = _query_text(value)
        key = " ".join(query.casefold().split())
        if query and key not in seen and len(queries) < MAX_SEARCH_QUERIES:
            seen.add(key)
            queries.append(query)

    add(name)

    identity = [name] if name else []
    for value in (intent.model, intent.article):
        part = _query_text(value)
        if part and not _phrase_in(name, part) and all(part.casefold() != item.casefold() for item in identity):
            identity.append(part)
    if identity and (len(identity) > 1 or not name):
        add(" ".join(identity))

    descriptors: list[str] = []
    manufacturer = _query_text(intent.manufacturer or row.get("manufacturer"))
    if manufacturer and not _phrase_in(name, manufacturer):
        descriptors.append(manufacturer)
    for key, value in intent.required_attributes.items():
        if str(key).strip().casefold() in _QUERY_IDENTIFIERS:
            continue
        label = _query_text(key)
        observed = _query_text(value)
        if label and observed and not _phrase_in(name, f"{label} {observed}"):
            descriptors.append(f"{label} {observed}")
        if len(descriptors) >= 3:
            break
    if descriptors:
        add(" ".join(part for part in (name, *descriptors) if part))

    synonyms = _query_values(row.get("search_synonyms"))
    for synonym in synonyms:
        add(synonym)
    for synonym in proposed_queries:
        add(synonym)

    baseline_queries = {
        " ".join(query.casefold().split())
        for query in (
            name,
            " ".join(part for part in (name, _query_text(intent.model)) if part),
            _query_text(intent.article),
        )
        if query
    }
    for proposed in intent.search_queries:
        if " ".join(_query_text(proposed).casefold().split()) not in baseline_queries:
            add(proposed)

    return tuple(queries)


def _standalone_identity_queries(public_name: str, intent: ProductIntent) -> tuple[str, ...]:
    queries: list[str] = []
    seen = {" ".join(public_name.casefold().split())}
    for value in (intent.article, intent.model):
        query = _query_text(value)
        key = " ".join(query.casefold().split())
        if query and key not in seen:
            seen.add(key)
            queries.append(query)
    return tuple(queries)


def _combined_identity_query(public_name: str, intent: ProductIntent) -> str:
    name = _query_text(intent.normalized_name or public_name)
    parts = [name] if name else []
    for value in (intent.model, intent.article):
        part = _query_text(value)
        if part and not _phrase_in(name, part) and all(part.casefold() != item.casefold() for item in parts):
            parts.append(part)
    return " ".join(parts) if len(parts) > 1 else ""


def _interleave_unique_urls(result_sets: list[list[str]], *, limit: int) -> list[str]:
    """Interleave by rank, redistributing skipped, duplicate, empty, and short results."""
    if limit <= 0:
        return []
    selected: list[str] = []
    seen: set[str] = set()
    max_rank = max((len(results) for results in result_sets), default=0)
    for rank in range(max_rank):
        for results in result_sets:
            if rank >= len(results):
                continue
            url = results[rank]
            if url in seen:
                continue
            seen.add(url)
            selected.append(url)
            if len(selected) >= limit:
                return selected
    return selected


def _interleave_unique_cards(
    result_sets: list[list[WebCard]], *, limit: int,
) -> list[WebCard]:
    """Select cards evenly across page results without reserving unused slots."""
    if limit <= 0:
        return []
    selected: list[WebCard] = []
    seen: set[str] = set()
    max_rank = max((len(cards) for cards in result_sets), default=0)
    for rank in range(max_rank):
        for cards in result_sets:
            if rank >= len(cards):
                continue
            card = cards[rank]
            if card.card_id in seen:
                continue
            seen.add(card.card_id)
            selected.append(card)
            if len(selected) >= limit:
                return selected
    return selected


def _select_web_cards(
    page_card_sets: list[list[WebCard]], intent: ProductIntent,
    source_conflicts: tuple[str, ...], limit: int,
) -> list[WebCard]:
    assessed_sets: list[list[WebCard]] = []
    rejected_sets: list[list[WebCard]] = []
    seen_cards: set[str] = set()
    for cards in page_card_sets:
        eligible: list[WebCard] = []
        rejected: list[WebCard] = []
        for card in cards[:MAX_PUBLISHED_CARDS]:
            if card.card_id in seen_cards:
                continue
            seen_cards.add(card.card_id)
            assessed = _assess_web_card(card, intent, source_conflicts)
            (rejected if assessed.match == MatchDecision.REJECT else eligible).append(assessed)
        assessed_sets.append(eligible)
        rejected_sets.append(rejected)
    confirmed_sets = [
        [card for card in cards if card.match == MatchDecision.MATCH]
        for cards in assessed_sets
    ]
    selected_cards = _interleave_unique_cards(confirmed_sets, limit=limit)
    selected_ids = {card.card_id for card in selected_cards}
    remaining_eligible_sets = [
        [card for card in cards if card.card_id not in selected_ids]
        for cards in assessed_sets
    ]
    if len(selected_cards) < limit:
        selected_cards.extend(_interleave_unique_cards(
            remaining_eligible_sets, limit=limit - len(selected_cards),
        ))
    if len(selected_cards) < limit:
        selected_cards.extend(_interleave_unique_cards(
            rejected_sets, limit=limit - len(selected_cards),
        ))
    return selected_cards[:limit]


class WebSelection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    card_id: str
    variant_id: str
    card_version: str | None = None
    selected_at: datetime


class WebRun(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    revision: int
    row_fingerprint: str
    created_at: datetime
    status: Literal["queued", "running", "completed", "empty", "partial", "failed", "interrupted", "expired"]
    cards: tuple[WebCard, ...] = ()
    reason: str | None = None
    selection: WebSelection | None = None
    search_operations: int = Field(default=0, ge=0, le=MAX_SEARCH_QUERIES)
    page_http_attempts: int = Field(default=0, ge=0, le=MAX_PAGES)
    qualified_candidates: int = Field(default=0, ge=0, le=MAX_PAGES * MAX_PUBLISHED_CARDS)


class StaleWebRun(ValueError):
    pass


class UnknownWebCard(ValueError):
    pass


class _OfflineWebAdapter:
    key = WEB_PROVIDER
    affinity = ProviderAffinity(adapter_revision="web-search-v3")

    def __init__(
        self, transport: OfflineWebTransport, public_name: str, queries: tuple[str, ...],
        publish: Callable[[list[WebCard], int, int, int], list[WebCard]],
        *, source_conflicts: tuple[str, ...] = (),
        search_budget: SearchOperationBudget | None = None, run_id: str = "offline-run",
        per_job_search_limit: int = MAX_SEARCH_QUERIES, daily_search_limit: int = 0,
        page_limit: int = MAX_PAGES, card_limit: int = MAX_PUBLISHED_CARDS,
        parallel_downloads: int = MAX_PAGE_DOWNLOAD_CONCURRENCY,
        execution_enabled: Callable[[], bool] | None = None,
    ) -> None:
        self.transport = transport
        self.public_name = public_name
        self.queries = queries
        self.publish = publish
        self.source_conflicts = source_conflicts
        self.search_budget = search_budget
        self.run_id = run_id
        self.per_job_search_limit = min(
            max(1, int(per_job_search_limit)), MAX_SEARCH_QUERIES, MAX_SEARCH_OPERATIONS_PER_JOB,
        )
        self.daily_search_limit = min(max(0, int(daily_search_limit)), SERVER_DAILY_SEARCH_OPERATION_CAP)
        self.page_limit = min(max(0, int(page_limit)), MAX_PAGES)
        self.card_limit = min(max(0, int(card_limit)), MAX_PUBLISHED_CARDS)
        self.parallel_downloads = min(max(1, int(parallel_downloads)), MAX_PAGE_DOWNLOAD_CONCURRENCY)
        self.execution_enabled = execution_enabled or (lambda: True)
        self.page_attempts = PageAttemptBudget(self.page_limit)
        self.candidate_count = 0
        self.stop_reason: str | None = None
        self._failure_category: ProviderFailureCategory | None = None
        self.source_disabled = False

    def _is_enabled(self) -> bool:
        try:
            enabled = self.execution_enabled() is True
        except Exception:
            enabled = False
        if not enabled:
            self._disable()
        return enabled

    def _disable(self) -> None:
        self.source_disabled = True
        self.stop_reason = "source_disabled"

    def request_identity(
        self, intent: ProductIntent, *, limit: int, execution_scope_id: str,
    ) -> ProviderSearchRequestIdentity:
        return ProviderSearchRequestIdentity(
            execution_scope_id=execution_scope_id,
            provider_key=self.key,
            request_fingerprint=stable_fingerprint([
                self.public_name, self.queries, intent.fingerprint, limit,
                self.per_job_search_limit, self.daily_search_limit,
                self.page_limit, self.card_limit, self.parallel_downloads,
            ]),
            affinity=self.affinity,
            limit=limit,
        )

    def execute_search(
        self, intent: ProductIntent, *, limit: int, request_counter: ProviderRequestCounter,
    ) -> ProviderSearchOutcome:
        card_limit = min(max(0, int(limit)), self.card_limit, MAX_PUBLISHED_CARDS)
        page_limit = self.page_limit
        if card_limit == 0 or page_limit == 0:
            return ProviderSearchOutcome(
                provider_key=self.key,
                state=ProviderSearchState.EMPTY,
                request_count=request_counter.request_count,
                affinity=self.affinity,
            )

        is_live = getattr(self.transport, "is_live", False) is True
        if is_live and self.search_budget is None:
            self.stop_reason = "search_budget_unavailable"
            self._failure_category = ProviderFailureCategory.MISCONFIGURED
            return ProviderSearchOutcome(
                provider_key=self.key,
                state=ProviderSearchState.FAILURE,
                request_count=request_counter.request_count,
                failure_category=self._failure_category,
                affinity=self.affinity,
            )

        query_limit = min(self.per_job_search_limit, MAX_SEARCH_QUERIES)
        primary_queries = self.queries[:min(INITIAL_SEARCH_QUERIES, query_limit)]
        query_results: list[list[str]] = []
        seen_result_urls: set[str] = set()
        attempted_queries: set[str] = set()
        failed = False
        budget_blocked = False

        def collect(query: str) -> bool:
            nonlocal failed, budget_blocked
            key = " ".join(query.casefold().split())
            if key in attempted_queries or len(attempted_queries) >= query_limit or budget_blocked:
                return False
            if not self._is_enabled():
                query_results.append([])
                return False
            attempted_queries.add(key)
            reservation_id: int | None = None
            authorized = False
            try:
                if is_live:
                    reservation_id = self.search_budget.reserve_attempt(
                        self.run_id,
                        per_job_limit=self.per_job_search_limit,
                        daily_limit=self.daily_search_limit,
                    )
                    self.search_budget.wait_for_rate_slot(reservation_id)
                    if not self._is_enabled():
                        raise SearchExecutionDisabled

                    def authorize_start() -> None:
                        nonlocal authorized
                        if not self._is_enabled():
                            raise SearchExecutionDisabled
                        self.search_budget.authorize_attempt(
                            reservation_id,
                            per_job_limit=self.per_job_search_limit,
                            daily_limit=self.daily_search_limit,
                            before_authorize=self._require_enabled,
                        )
                        request_counter.record_outbound_attempt()
                        authorized = True

                    payload = self.transport.search_xml(
                        query,
                        before_request=lambda: self._require_enabled(),
                        before_send=authorize_start,
                    )
                    if not authorized:
                        raise SearchBudgetUnavailable
                else:
                    payload = self.transport.search_xml(query)
            except SearchBudgetExceeded:
                budget_blocked = True
                self.stop_reason = "search_budget_exhausted"
                self._failure_category = ProviderFailureCategory.RATE_LIMITED
                query_results.append([])
                return False
            except SearchBudgetUnavailable:
                if reservation_id is not None and not authorized:
                    self.search_budget.cancel_attempt(reservation_id)
                budget_blocked = True
                self.stop_reason = "search_budget_unavailable"
                self._failure_category = ProviderFailureCategory.MISCONFIGURED
                query_results.append([])
                return False
            except SearchExecutionDisabled:
                if reservation_id is not None and not authorized:
                    self.search_budget.cancel_attempt(reservation_id)
                self._disable()
                query_results.append([])
                return False
            except Exception as exc:
                failed = True
                category = getattr(exc, "category", ProviderFailureCategory.TRANSPORT)
                self._failure_category = category if isinstance(category, ProviderFailureCategory) else ProviderFailureCategory.TRANSPORT
                if reservation_id is not None:
                    if authorized:
                        self.search_budget.record_outcome(reservation_id, _budget_outcome(self._failure_category))
                    else:
                        self.search_budget.cancel_attempt(reservation_id)
                query_results.append([])
                return False
            if reservation_id is not None:
                self.search_budget.record_outcome(reservation_id, "completed")
            try:
                urls = search_urls(payload)
            except (InvalidWebContent, OSError):
                self._failure_category = ProviderFailureCategory.INVALID_RESPONSE
                failed = True
                urls = []
            novel = any(url not in seen_result_urls for url in urls)
            seen_result_urls.update(urls)
            query_results.append(urls)
            return novel

        for query in primary_queries:
            collect(query)
            if budget_blocked or self.source_disabled:
                break

        page_card_sets: list[list[WebCard]] = []
        loaded_urls: set[str] = set()

        def load_new_urls(candidates: list[str], maximum: int) -> None:
            nonlocal failed
            if not self._is_enabled():
                return
            urls_to_load = [url for url in candidates if url not in loaded_urls][:maximum]
            if not urls_to_load:
                return
            loaded_urls.update(urls_to_load)
            def publish_completed_pages(partial_results: list[list[WebCard]]) -> None:
                combined = [*page_card_sets, *partial_results]
                self.candidate_count = self._candidate_count(combined, intent)
                selected = _select_web_cards(combined, intent, self.source_conflicts, card_limit)
                self.publish(
                    selected, request_counter.request_count, self.page_attempts.count,
                    self.candidate_count,
                )

            results, had_failure = self._download_pages(
                urls_to_load, on_page_complete=publish_completed_pages,
            )
            failed = failed or had_failure
            page_card_sets.extend(results)

        initial_urls = _interleave_unique_urls(
            query_results,
            limit=min(INITIAL_PAGE_BUDGET, page_limit),
        )
        load_new_urls(initial_urls, min(INITIAL_PAGE_BUDGET, page_limit))
        self.candidate_count = self._candidate_count(page_card_sets, intent)

        if self.candidate_count < MIN_SEARCH_CANDIDATES and not budget_blocked and not self.source_disabled:
            expansion_queries = [
                *_standalone_identity_queries(self.public_name, intent),
                *self.queries[len(primary_queries):query_limit],
            ]
            seen_expansion: set[str] = set()
            for query in expansion_queries:
                key = " ".join(query.casefold().split())
                if not query or key in seen_expansion or key in attempted_queries:
                    continue
                seen_expansion.add(key)
                if len(attempted_queries) >= query_limit:
                    break
                collect(query)
                if budget_blocked or self.source_disabled:
                    break
                all_urls = _interleave_unique_urls(query_results, limit=page_limit)
                load_new_urls(all_urls, max(0, page_limit - len(loaded_urls)))
                self.candidate_count = self._candidate_count(page_card_sets, intent)
                if self.candidate_count >= MIN_SEARCH_CANDIDATES:
                    break

        # A query may return more than the initial 12 pages even when it did
        # not provide enough relevant candidates. Continue only while the
        # validated-candidate threshold remains unmet.
        if (self.candidate_count < MIN_SEARCH_CANDIDATES and len(loaded_urls) < page_limit
                and not self.source_disabled):
            all_urls = _interleave_unique_urls(query_results, limit=page_limit)
            load_new_urls(all_urls, page_limit - len(loaded_urls))
            self.candidate_count = self._candidate_count(page_card_sets, intent)

        selected_cards = _select_web_cards(page_card_sets, intent, self.source_conflicts, card_limit)
        selected_cards = self.publish(
            selected_cards, request_counter.request_count, self.page_attempts.count,
            self.candidate_count,
        )
        offers = tuple(card.offer() for card in selected_cards)

        page_budget_blocked = self.stop_reason == "page_budget_exhausted"
        insufficient_cards = bool(offers) and self.candidate_count < MIN_SEARCH_CANDIDATES
        has_issue = failed or budget_blocked or page_budget_blocked or self.source_disabled
        if insufficient_cards and not has_issue and self.stop_reason is None:
            self.stop_reason = "insufficient_candidates"
        if has_issue:
            state = ProviderSearchState.PARTIAL_SUCCESS if offers else ProviderSearchState.FAILURE
        else:
            state = ProviderSearchState.SUCCESS if offers else ProviderSearchState.EMPTY
        failure_category = self._failure_category
        if failed and failure_category is None:
            failure_category = ProviderFailureCategory.INVALID_RESPONSE
        if budget_blocked and failure_category is None:
            failure_category = ProviderFailureCategory.RATE_LIMITED
        return ProviderSearchOutcome(
            provider_key=self.key,
            state=state,
            offers=offers,
            request_count=request_counter.request_count,
            failure_category=failure_category if has_issue else None,
            affinity=self.affinity,
        )

    def _candidate_count(self, page_card_sets: list[list[WebCard]], intent: ProductIntent) -> int:
        matched: set[str] = set()
        for cards in page_card_sets:
            for card in cards:
                if card.card_id in matched:
                    continue
                if _assess_web_card(card, intent, self.source_conflicts).match == MatchDecision.MATCH:
                    matched.add(card.card_id)
        return len(matched)

    def _download_pages(
        self, urls: list[str], *,
        on_page_complete: Callable[[list[list[WebCard]]], None] | None = None,
    ) -> tuple[list[list[WebCard]], bool]:
        if not urls:
            return [], False
        page_sets: dict[int, list[WebCard]] = {}
        failed = False
        blocked_by_budget = False
        pending_indexes = list(range(len(urls)))
        active_hosts: set[str] = set()
        in_flight: dict[Future, tuple[int, str]] = {}
        is_live = getattr(self.transport, "is_live", False) is True

        def host_key(url: str) -> str:
            try:
                host = urlsplit(url).hostname
            except ValueError:
                host = None
            return (host or url).casefold().rstrip(".")

        def load(url: str) -> list[WebCard]:
            if not self._is_enabled():
                raise SearchExecutionDisabled
            if is_live:
                def before_attempt() -> None:
                    if not self._is_enabled():
                        raise SearchExecutionDisabled
                    self.page_attempts.reserve_attempt()

                result_method = getattr(self.transport, "page_html_result", None)
                if callable(result_method):
                    result = result_method(
                        url,
                        before_resolve=lambda: self._require_enabled(),
                        before_request=before_attempt,
                        before_send=lambda: self._require_enabled(),
                    )
                    payload, extracted_url = result.body, result.final_url
                else:
                    payload = self.transport.page_html(
                        url,
                        before_resolve=lambda: self._require_enabled(),
                        before_request=before_attempt,
                        before_send=lambda: self._require_enabled(),
                    )
                    extracted_url = url
            else:
                self.page_attempts.reserve_attempt()
                payload = self.transport.page_html(url)
                extracted_url = url
            return page_cards(payload, extracted_url, search_result_url=url)[:MAX_PUBLISHED_CARDS]

        with ThreadPoolExecutor(max_workers=self.parallel_downloads, thread_name_prefix="averon-web-page") as pool:
            while pending_indexes or in_flight:
                while (pending_indexes and len(in_flight) < self.parallel_downloads
                       and not blocked_by_budget and not self.source_disabled):
                    selected_pos = next((
                        position for position, index in enumerate(pending_indexes)
                        if host_key(urls[index]) not in active_hosts
                    ), None)
                    if selected_pos is None:
                        break
                    index = pending_indexes.pop(selected_pos)
                    host = host_key(urls[index])
                    active_hosts.add(host)
                    future = pool.submit(load, urls[index])
                    in_flight[future] = (index, host)
                if not in_flight:
                    break
                done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                for future in done:
                    index, host = in_flight.pop(future)
                    active_hosts.discard(host)
                    try:
                        page_sets[index] = future.result()
                    except PageAttemptLimitExceeded:
                        blocked_by_budget = True
                        self.stop_reason = "page_budget_exhausted"
                    except SearchExecutionDisabled:
                        self._disable()
                    except Exception:
                        failed = True
                    else:
                        if on_page_complete is not None:
                            on_page_complete([page_sets[i] for i in sorted(page_sets)])
        if blocked_by_budget:
            return [page_sets[index] for index in sorted(page_sets)], failed
        return [page_sets[index] for index in sorted(page_sets)], failed

    def _require_enabled(self) -> None:
        if not self._is_enabled():
            raise SearchExecutionDisabled


def web_filesystem_path(path: Path) -> Path:
    """Use native extended paths for web snapshots on Windows."""
    if os.name != "nt":
        return path
    native = os.path.normpath(str(path.absolute()))
    if native.startswith("\\\\?\\"):
        return Path(native)
    prefix = "\\\\?\\UNC\\" if native.startswith("\\\\") else "\\\\?\\"
    return Path(prefix + (native[2:] if native.startswith("\\\\") else native))


class InternetSearchLite:
    """Durable one-row snapshots over a bounded web search transport."""

    def __init__(
        self, transport: OfflineWebTransport, write_json: Callable[[Path, object], None],
        *, offline_understanding: Callable[
            [dict, ProductIntent], ProductUnderstandingResult | None,
        ] | None = None,
        execution_enabled: Callable[[], bool] | None = None,
        search_budget: SearchOperationBudget | None = None,
        per_job_search_limit: int = MAX_SEARCH_QUERIES,
        daily_search_limit: int = 0,
        page_limit: int = MAX_PAGES,
        card_limit: int = MAX_PUBLISHED_CARDS,
        parallel_downloads: int = MAX_PAGE_DOWNLOAD_CONCURRENCY,
    ) -> None:
        self.transport = transport
        self.write_json = write_json
        self.offline_understanding = offline_understanding
        self.execution_enabled = execution_enabled or (lambda: True)
        self.search_budget = search_budget
        self.per_job_search_limit = min(max(1, int(per_job_search_limit)), MAX_SEARCH_QUERIES)
        self.daily_search_limit = min(max(0, int(daily_search_limit)), SERVER_DAILY_SEARCH_OPERATION_CAP)
        self.page_limit = min(max(0, int(page_limit)), MAX_PAGES)
        self.card_limit = min(max(0, int(card_limit)), MAX_PUBLISHED_CARDS)
        self.parallel_downloads = min(max(1, int(parallel_downloads)), MAX_PAGE_DOWNLOAD_CONCURRENCY)
        self.lock = RLock()
        self.active: set[Path] = set()

    def folder(self, owner: str, workspace_root: Path, row_id: str) -> Path:
        return web_filesystem_path(workspace_root / "web" / stable_fingerprint([owner, row_id])[:32])

    def _save(self, path: Path, run: WebRun) -> WebRun:
        self.write_json(path, run.model_dump(mode="json"))
        return run

    def _read(self, path: Path) -> WebRun:
        run = WebRun.model_validate_json(path.read_bytes())
        if run.run_id != path.stem:
            raise ValueError("Internet run identity mismatch")
        if run.status in {"queued", "running"} and path not in self.active:
            run = self._save(path, run.model_copy(update={"status": "interrupted", "reason": "interrupted"}))
        return run

    def read(self, folder: Path, run_id: str) -> WebRun:
        if not re.fullmatch(r"[a-f0-9]{32}", run_id):
            raise FileNotFoundError
        with self.lock:
            return self._read(folder / f"{run_id}.json")

    def latest(self, folder: Path) -> WebRun | None:
        with self.lock:
            return max(
                (self._read(path) for path in folder.glob("*.json")),
                key=lambda run: run.created_at,
                default=None,
            )

    def start(
        self, folder: Path, row: dict, revision: int, owner: str,
        service: SourcingService, submit: Callable[..., Job], enabled: Callable[[], bool],
    ) -> WebRun:
        fingerprint = stable_fingerprint(row)
        public_name = row["name"]
        row_snapshot = deepcopy(row)
        intent, source_conflicts = build_web_intent(row)
        queries = plan_web_search_queries(row_snapshot, intent)
        with self.lock:
            previous = self.latest(folder)
            if (previous and previous.status in {"queued", "running"}
                    and previous.revision == revision and previous.row_fingerprint == fingerprint):
                return previous
            run = WebRun(
                run_id=uuid4().hex,
                revision=revision,
                row_fingerprint=fingerprint,
                created_at=datetime.now(timezone.utc),
                status="queued",
            )
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{run.run_id}.json"
            self._save(path, run)
            self.active.add(path)

        def release() -> None:
            with self.lock:
                self.active.discard(path)

        def finish(job: Job) -> None:
            with self.lock:
                current = self._read(path)
                if job.status == "expired":
                    self._save(path, current.model_copy(update={
                        "status": "expired", "reason": "JOB_QUEUE_EXPIRED",
                    }))
                elif current.status in {"queued", "running"}:
                    status = ("partial" if current.cards else "failed") if job.status == "failed" else "interrupted"
                    self._save(path, current.model_copy(update={
                        "status": status, "reason": job.error_code or "interrupted",
                    }))

        def execute(_progress) -> None:
            def currently_enabled() -> bool:
                try:
                    return enabled() is True and self.execution_enabled() is True
                except Exception:
                    return False

            if currently_enabled():
                self._execute(
                    path, public_name, row_snapshot, queries, intent, source_conflicts, service,
                    execution_enabled=currently_enabled,
                )
            else:
                self._finish_disabled(path)

        try:
            submit(execute, lane=INTERNET_SOURCING, kind=WEB_PROVIDER, owner_id=owner,
                   release_callbacks=[release], on_finished=finish)
        except Exception:
            release()
            with self.lock:
                self._save(path, run.model_copy(update={"status": "failed", "reason": "admission"}))
            raise
        return run

    def _execute(
        self, path: Path, public_name: str, row: dict, queries: tuple[str, ...], intent: ProductIntent,
        source_conflicts: tuple[str, ...], service: SourcingService,
        *, execution_enabled: Callable[[], bool],
    ) -> None:
        if not execution_enabled():
            self._finish_disabled(path)
            return
        with self.lock:
            run = self._read(path)
            self._save(path, run.model_copy(update={"status": "running"}))

        if self.offline_understanding is not None:
            try:
                if not execution_enabled():
                    self._finish_disabled(path)
                    return
                understanding = self.offline_understanding(
                    deepcopy(row), intent.model_copy(deep=True),
                )
                if (understanding is not None
                        and understanding.baseline_intent.source_row_id == intent.source_row_id):
                    # ProductUnderstanding proposals widen discovery only; matching keeps the baseline intent.
                    proposal = understanding.ai_proposal or understanding.resolved_intent
                    queries = plan_web_search_queries(
                        row, intent, proposed_queries=tuple(proposal.search_queries),
                    )
            except Exception:
                # Understanding is advisory; the deterministic search plan is always available.
                queries = plan_web_search_queries(row, intent)

        def publish(
            cards: list[WebCard], search_operations: int, page_http_attempts: int,
            qualified_candidates: int,
        ) -> list[WebCard]:
            versioned = [card.model_copy(update={"card_version": stable_fingerprint([
                run.run_id, run.revision, run.row_fingerprint, card.model_dump(mode="json"),
            ])}) for card in cards]
            with self.lock:
                current = self._read(path)
                if current.status != "running":
                    return list(current.cards)
                if current.selection is not None:
                    selected = next((card for card in current.cards if (
                        card.card_id == current.selection.card_id
                        and card.variant_id == current.selection.variant_id
                        and card.card_version == current.selection.card_version
                    )), None)
                    selected_is_current = selected is not None and any(
                        card.card_id == selected.card_id
                        and card.variant_id == selected.variant_id
                        and card.card_version == selected.card_version
                        for card in versioned
                    )
                    if selected is not None and not selected_is_current:
                        versioned = [card for card in versioned if not (
                            card.card_id == selected.card_id and card.variant_id == selected.variant_id
                        )]
                        if len(versioned) >= self.card_limit:
                            versioned = versioned[:max(0, self.card_limit - 1)]
                        versioned.append(selected)
                self._save(path, current.model_copy(update={
                    "cards": tuple(versioned),
                    "search_operations": search_operations,
                    "page_http_attempts": page_http_attempts,
                    "qualified_candidates": qualified_candidates,
                }))
            return versioned

        adapter = _OfflineWebAdapter(
            self.transport, public_name, queries, publish,
            source_conflicts=source_conflicts,
            search_budget=self.search_budget,
            run_id=run.run_id,
            per_job_search_limit=self.per_job_search_limit,
            daily_search_limit=self.daily_search_limit,
            page_limit=self.page_limit,
            card_limit=self.card_limit,
            parallel_downloads=self.parallel_downloads,
            execution_enabled=execution_enabled,
        )
        outcome = None
        try:
            execution = service.execute_provider_selection(
                intent,
                selection=ProviderSelection(provider_keys=(WEB_PROVIDER,)),
                limit=self.card_limit,
                execution_scope=ProviderExecutionScope(execution_scope_id=run.run_id),
                provider_runner=ProviderRunner({
                    WEB_PROVIDER: adapter,
                }),
            )
            outcome = execution.outcomes[0]
            success = outcome.state in {ProviderSearchState.SUCCESS, ProviderSearchState.EMPTY}
        except Exception:
            success = False

        with self.lock:
            current = self._read(path)
            if current.status != "running":
                return
            if current.cards:
                status = "completed" if success else "partial"
            else:
                status = "empty" if success else "failed"
            reason = (
                "insufficient_candidates" if success and adapter.stop_reason == "insufficient_candidates"
                else (None if success else adapter.stop_reason or _outcome_reason(outcome))
            )
            self._save(path, current.model_copy(update={
                "status": status,
                "reason": reason,
                "search_operations": outcome.request_count if outcome is not None else 0,
                "page_http_attempts": adapter.page_attempts.count,
                "qualified_candidates": adapter.candidate_count,
            }))

    def _finish_disabled(self, path: Path) -> None:
        with self.lock:
            current = self._read(path)
            status = "partial" if current.cards else "failed"
            self._save(path, current.model_copy(update={"status": status, "reason": "source_disabled"}))

    def select(
        self, folder: Path, run_id: str, card_id: str, variant_id: str, card_version: str,
        row: dict, revision: int,
    ) -> WebRun:
        with self.lock:
            run = self.read(folder, run_id)
            if revision != run.revision or stable_fingerprint(row) != run.row_fingerprint:
                raise StaleWebRun
            card = next((card for card in run.cards if card.card_id == card_id and card.variant_id == variant_id), None)
            if card is None:
                raise UnknownWebCard
            if card.card_version != card_version:
                raise StaleWebRun
            if run.selection and run.selection.card_version == card_version:
                return run
            selection = WebSelection(
                card_id=card_id, variant_id=variant_id, card_version=card_version,
                selected_at=datetime.now(timezone.utc),
            )
            return self._save(folder / f"{run_id}.json", run.model_copy(update={"selection": selection}))
