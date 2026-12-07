from __future__ import annotations

import time
from decimal import Decimal
from datetime import datetime, timezone
import hashlib
import json
import uuid
from typing import Any, Callable

from averon_import.core.unit_normalization import normalize_sourcing_unit_family
from averon_import.services.sourcing.provider_commercial import (
    ProviderCommercialEvaluation,
    evaluate_provider_commercial_evidence,
)
from averon_import.services.sourcing.provider_commercial_selection import (
    ProviderCommercialSelection,
    select_provider_commercial_winner,
)
from averon_import.services.sourcing.cache import SourcingCache
from averon_import.services.sourcing.matching import (
    OfferMatcher,
    recommended_offer,
    review_candidate,
)
from averon_import.services.sourcing.models import (
    MatchDecision,
    MatchResult,
    ProductIntent,
    ProductUnderstandingProvenance,
    ProductUnderstandingResult,
    ProjectSourcingResult,
    SourcingRankingResult,
    SourcingNotice,
    SourcingProviderRuntimeState,
    SourcingResult,
    SourcingRouteMetadata,
    SourcingSourceMode,
    SourcingProviderOutcome,
    SourcingCommercialEvidence,
    dedupe_sourcing_notices,
)
from averon_import.services.sourcing.providers.one_c_history import (
    HistoryLookupResult,
    HistoryMatchOutcome,
    OneCHistoryProvider,
    _valid_purchase_date,
)
from averon_import.services.sourcing.product_understanding import (
    SourcingAIService,
    build_fallback_intent,
)
from averon_import.services.sourcing.providers.base import (
    SourcingProvider,
    SourcingProviderError,
    get_provider_capabilities,
    get_provider_cache_policy,
    normalize_provider_runtime_state,
)
from averon_import.services.sourcing.providers.contracts import (
    ProviderSelection,
    index_offers_by_provider_identity,
)
from averon_import.services.sourcing.providers.execution import (
    ProviderExecutionResult,
    ProviderExecutionScope,
    ProviderRunner,
    ProviderRunnerConfigurationError,
)
from averon_import.services.sourcing.provider_matching import (
    ProviderMatchEvaluation,
    ProviderMatchEvaluator,
)


def _price_unit_family(value: Any) -> str | None:
    return normalize_sourcing_unit_family(value)


def _units_compatible(source_unit: Any, price_unit: Any) -> bool:
    """Return true only for an explicit, known unit family match."""

    source_family = _price_unit_family(source_unit)
    price_family = _price_unit_family(price_unit)
    return source_family is not None and source_family == price_family


_PROVIDER_IDENTITY_CONFLICT_MESSAGE = (
    "Поставщик вернул конфликтующие данные для одного предложения. "
    "Результат переведён на ручную проверку."
)


def _offer_stable_signature(offer) -> str:
    return json.dumps(
        offer.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _canonicalize_provider_offers(offers):
    """Deduplicate equal provider records and retain conflicting variants."""

    offers = list(offers)
    try:
        index_offers_by_provider_identity(offers)
    except ValueError:
        pass
    else:
        # Preserve the provider's established ordering while selecting only
        # byte-for-byte equivalent records for repeated composite identities.
        canonical = []
        seen = set()
        for offer in offers:
            identity = (offer.provider, offer.offer_id)
            if identity in seen:
                continue
            seen.add(identity)
            canonical.append(offer)
        return canonical, set()

    grouped = {}
    identity_order = []
    for offer in offers:
        identity = (offer.provider, offer.offer_id)
        if identity not in grouped:
            grouped[identity] = []
            identity_order.append(identity)
        if not any(existing == offer for existing in grouped[identity]):
            grouped[identity].append(offer)

    conflicts = {
        identity for identity, variants in grouped.items() if len(variants) > 1
    }
    canonical = []
    for identity in identity_order:
        variants = grouped[identity]
        if identity in conflicts:
            variants = sorted(variants, key=_offer_stable_signature)
        canonical.extend(variants)
    return canonical, conflicts


def _match_provider_identity_conflicts(matches, conflicts):
    """Demote only ambiguous identity variants and keep their facts aligned."""

    return [
        match.model_copy(update={
            "decision": MatchDecision.REVIEW,
            "explanation": _PROVIDER_IDENTITY_CONFLICT_MESSAGE,
            "ai_evidence": {},
        })
        if (match.offer.provider, match.offer.offer_id) in conflicts
        else match
        for match in matches
    ]


def _provider_identity_conflict_notice() -> SourcingNotice:
    return SourcingNotice(
        code="PROVIDER_IDENTITY_CONFLICT",
        severity="error",
        message=_PROVIDER_IDENTITY_CONFLICT_MESSAGE,
    )


class SourcingService:
    """Coordinates understanding, provider retrieval, matching and safe totals."""

    def __init__(
        self,
        providers: dict[str, SourcingProvider],
        *,
        default_provider: str = "local_catalog",
        ai: SourcingAIService | None = None,
        matcher: OfferMatcher | None = None,
        cache: SourcingCache | None = None,
        one_c_history_provider: OneCHistoryProvider | None = None,
        provider_runner: ProviderRunner | None = None,
    ):
        self.providers = providers
        self.default_provider = default_provider
        self.ai = ai or SourcingAIService()
        self.matcher = matcher or OfferMatcher()
        self.cache = cache or SourcingCache()
        self.one_c_history_provider = one_c_history_provider
        self.provider_runner = provider_runner

    def provider(self, key: str | None = None) -> SourcingProvider:
        selected = key or self.default_provider
        if selected not in self.providers:
            raise ValueError(f"Неизвестный sourcing provider: {selected}")
        return self.providers[selected]

    def execute_provider_selection(
        self,
        intent: ProductIntent,
        *,
        selection: ProviderSelection,
        limit: int,
        execution_scope: ProviderExecutionScope,
        provider_runner: ProviderRunner | None = None,
    ) -> ProviderExecutionResult:
        """Retrieve offers through the explicitly selected outcome-native providers.

        This internal boundary deliberately stops at retrieval: matching,
        ranking, legacy caches, health checks, and durable writes remain in
        their existing caller-owned flows.
        """

        runner = provider_runner or self.provider_runner
        if runner is None:
            raise ProviderRunnerConfigurationError(
                "outcome-native provider runner is not configured",
            )
        return runner.run(
            selection=selection,
            intent=intent,
            limit=limit,
            scope=execution_scope,
        )

    def evaluate_provider_execution(
        self,
        intent: ProductIntent,
        execution: ProviderExecutionResult,
    ) -> ProviderMatchEvaluation:
        """Match one existing execution locally, without repeating retrieval."""

        return ProviderMatchEvaluator(self.matcher).evaluate(intent, execution)

    def evaluate_provider_commercial_evidence(
        self,
        evaluation: ProviderMatchEvaluation,
    ) -> ProviderCommercialEvaluation:
        """Resolve commercial facts locally after explicit identity evaluation."""

        return evaluate_provider_commercial_evidence(evaluation)

    def select_provider_commercial_winner(
        self,
        commercial_evaluation: ProviderCommercialEvaluation,
    ) -> ProviderCommercialSelection:
        """Select locally within the strongest returned identity cohort."""

        return select_provider_commercial_winner(commercial_evaluation)

    def search_intent_provider_selection(
        self,
        intent: ProductIntent,
        *,
        selection: ProviderSelection,
        limit: int,
        execution_scope: ProviderExecutionScope,
        provider_runner: ProviderRunner | None = None,
        understanding: ProductUnderstandingResult | None = None,
    ) -> SourcingResult:
        """Run the approved outcome-native chain for an explicit provider set."""
        started = time.perf_counter()
        execution = self.execute_provider_selection(
            intent,
            selection=selection,
            limit=limit,
            execution_scope=execution_scope,
            provider_runner=provider_runner,
        )
        matching = self.evaluate_provider_execution(intent, execution)
        commercial = self.evaluate_provider_commercial_evidence(matching)
        winner = self.select_provider_commercial_winner(commercial)
        offers_by_reference = {
            (offer.provider, offer.offer_id): offer for offer in execution.offers
        }
        selected_reference = winner.selected_reference
        recommended = (
            offers_by_reference.get((selected_reference.provider_key, selected_reference.offer_id))
            if selected_reference is not None else None
        )
        review_reference = matching.review_candidate_reference
        review = next((
            match for match in matching.matches
            if review_reference is not None
            and match.offer.provider == review_reference.provider_key
            and match.offer.offer_id == review_reference.offer_id
        ), None)
        outcomes = [SourcingProviderOutcome(
            provider_key=item.provider_key,
            state=item.state.value,
            offers_returned_count=len(item.offers),
            retained_offer_count=len(item.offers),
            failure_category=item.failure_category.value if item.failure_category else None,
        ) for item in execution.outcomes]
        evidence = [SourcingCommercialEvidence(
            provider_key=item.offer_reference.provider_key,
            offer_id=item.offer_reference.offer_id,
            state=item.evidence_state.value,
            issue_codes=[code.value for code in item.issue_codes],
            vat_basis=item.vat_basis.value,
        ) for item in commercial.evidence]
        warnings = list(understanding.warnings) if understanding is not None else []
        notices = list(understanding.notices) if understanding is not None else []
        if winner.selected_reference is None and winner.candidate_references:
            notices.append(SourcingNotice(
                code="COMMERCIAL_SELECTION_REQUIRES_REVIEW",
                message="Совпадение найдено, но цена или коммерческие условия требуют проверки.",
            ))
        return SourcingResult(
            intent=intent,
            understanding=understanding,
            recommended_offer=recommended,
            review_candidate=review,
            offers=list(execution.offers),
            match_results=list(matching.matches),
            warnings=warnings,
            notices=dedupe_sourcing_notices(notices),
            timings={
                "total_s": round(time.perf_counter() - started, 6),
                "retrieval_s": sum(
                    timing.milliseconds / 1000
                    for outcome in execution.outcomes for timing in outcome.timings
                    if timing.stage in {"search", "catalog", "commercial"}
                ),
                "ai_rank_s": 0.0,
                "provider_request_count": float(execution.total_request_count),
            },
            ai_mode=understanding.mode if understanding is not None else "fallback",
            route=SourcingRouteMetadata(
                source_mode=SourcingSourceMode.PROVIDER_ONLY,
                final_source_kind="provider",
            ),
            provider_outcomes=outcomes,
            commercial_evidence=evidence,
            commercial_selection_state=winner.state.value,
            commercial_selection_reasons=[reason.value for reason in winner.reason_codes],
        )

    def set_ai(self, ai: SourcingAIService) -> None:
        self.ai = ai

    def understand_row(self, row: dict[str, Any]) -> ProductIntent:
        intent, _ = self.understand_row_with_warnings(row)
        return intent

    def understand_row_result(self, row: dict[str, Any]) -> ProductUnderstandingResult:
        result, _ = self._understand_row_result_with_cache(row)
        return result

    def cached_understanding_row_result(self, row: dict[str, Any]) -> ProductUnderstandingResult | None:
        """Return a compatible cached result without invoking any AI provider."""

        source = dict(row)
        cache_key = self._intent_cache_key(source)
        current_ai_identity = self.ai.cache_identity()
        cached = self.cache.get_understanding(cache_key)
        if cached is not None and self._can_reuse_understanding(cached, current_ai_identity):
            return cached
        return None

    def _understand_row_result_with_cache(
        self,
        row: dict[str, Any],
    ) -> tuple[ProductUnderstandingResult, bool]:
        source = dict(row)
        cache_key = self._intent_cache_key(source)
        current_ai_identity = self.ai.cache_identity()
        cached = self.cache.get_understanding(cache_key)
        if cached is not None and self._can_reuse_understanding(cached, current_ai_identity):
            return cached, True
        fallback = build_fallback_intent(source)
        result = self.ai.understand_with_audit(source, fallback)
        if self._can_persist_understanding(result, current_ai_identity):
            self.cache.set_understanding(cache_key, result)
        return result, False

    @staticmethod
    def _can_reuse_understanding(
        cached: ProductUnderstandingResult,
        current_ai_identity: dict[str, Any],
    ) -> bool:
        """Reject fallback entries stored under an active Qwen identity."""

        return not (
            str(current_ai_identity.get("mode") or "") == "qwen"
            and cached.mode == "fallback"
        )

    @staticmethod
    def _can_persist_understanding(
        result: ProductUnderstandingResult,
        current_ai_identity: dict[str, Any],
    ) -> bool:
        """Persist fallback only when fallback is the configured cache mode."""

        return not (
            str(current_ai_identity.get("mode") or "") == "qwen"
            and result.mode == "fallback"
        )

    def understand_row_with_warnings(self, row: dict[str, Any]) -> tuple[ProductIntent, list[str]]:
        result = self.understand_row_result(row)
        return result.resolved_intent, list(result.warnings)

    def search_row(
        self,
        row: dict[str, Any],
        *,
        provider_key: str | None = None,
        limit: int = 20,
        ai_rerank: bool = True,
        catalog_version: str | None = None,
    ) -> SourcingResult:
        understanding = self.understand_row_result(row)
        return self.search_intent(
            understanding.resolved_intent,
            provider_key=provider_key,
            limit=limit,
            warnings=list(understanding.warnings),
            notices=list(understanding.notices),
            understanding=understanding,
            ai_rerank=ai_rerank,
            catalog_version=catalog_version,
        )

    def search_row_routed(
        self,
        row: dict[str, Any],
        *,
        source_mode: SourcingSourceMode = SourcingSourceMode.PROVIDER_ONLY,
        provider_key: str | None = None,
        limit: int = 20,
        ai_rerank: bool = True,
    ) -> SourcingResult:
        mode = SourcingSourceMode(source_mode)
        if mode == SourcingSourceMode.PROVIDER_ONLY:
            return self.search_row(
                row,
                provider_key=provider_key,
                limit=limit,
                ai_rerank=ai_rerank,
            )
        understanding = self.understand_row_result(row)
        return self._route_understanding(
            understanding,
            source_mode=mode,
            provider_key=provider_key,
            limit=limit,
            ai_rerank=ai_rerank,
        )

    def search_intent_routed(
        self,
        intent: ProductIntent,
        *,
        source_intent: ProductIntent | None = None,
        source_mode: SourcingSourceMode = SourcingSourceMode.PROVIDER_ONLY,
        provider_key: str | None = None,
        limit: int = 20,
        ai_rerank: bool = True,
    ) -> SourcingResult:
        mode = SourcingSourceMode(source_mode)
        if mode != SourcingSourceMode.PROVIDER_ONLY and source_intent is None:
            raise ValueError("Для поиска по истории требуется исходная строка")
        if mode == SourcingSourceMode.PROVIDER_ONLY:
            return self.search_intent(
                intent,
                provider_key=provider_key,
                limit=limit,
                ai_rerank=ai_rerank,
            )
        understanding = ProductUnderstandingResult(
            baseline_intent=source_intent,
            resolved_intent=intent,
            provenance=ProductUnderstandingProvenance(
                provider="trusted_source_intent",
                parser_revision="routing-explicit-source-v1",
            ),
        )
        return self._route_understanding(
            understanding,
            source_mode=mode,
            provider_key=provider_key,
            limit=limit,
            ai_rerank=ai_rerank,
        )

    def _history_lookup(
        self,
        understanding: ProductUnderstandingResult,
        *,
        limit: int,
    ) -> HistoryLookupResult:
        if self.one_c_history_provider is None:
            return HistoryLookupResult(
                HistoryMatchOutcome.NO_MATCH,
                False,
                reason_code="history_unavailable",
            )
        try:
            return self.one_c_history_provider.lookup(
                understanding.resolved_intent,
                source_intent=understanding.baseline_intent,
                limit=limit,
            )
        except Exception:
            # History is a fail-closed routing signal; provider fallback may
            # still proceed, but no exception detail is exposed.
            return HistoryLookupResult(
                HistoryMatchOutcome.NO_MATCH,
                False,
                reason_code="history_unavailable",
            )

    def _route_understanding(
        self,
        understanding: ProductUnderstandingResult,
        *,
        source_mode: SourcingSourceMode,
        provider_key: str | None,
        limit: int,
        ai_rerank: bool,
        history_lookup: HistoryLookupResult | None = None,
        fallback_context: dict[str, Any] | None = None,
    ) -> SourcingResult:
        lookup = history_lookup or self._history_lookup(understanding, limit=limit)
        history_outcome = (
            lookup.outcome.value if lookup.available else "UNAVAILABLE"
        )
        if lookup.outcome == HistoryMatchOutcome.SAFE_MATCH and lookup.selected_offer is not None:
            offer = lookup.selected_offer
            purchase_date = str(offer.data_provenance.get("purchase_date") or "")
            parsed_date = _valid_purchase_date(purchase_date)
            age_days = (datetime.now(timezone.utc).date() - parsed_date).days if parsed_date else None
            route = SourcingRouteMetadata(
                source_mode=source_mode,
                final_source_kind="historical_purchase",
                history_outcome="SAFE_MATCH",
                history_safe_basis=lookup.safe_basis,
                history_reason_code=lookup.reason_code,
                history_catalog_version=lookup.catalog_version,
                history_candidate_count=len(lookup.candidates),
                history_selected_event_id=str(offer.data_provenance.get("selected_event_id") or "")[:180],
                history_purchase_date=purchase_date,
                history_age_days=age_days,
            )
            return SourcingResult(
                intent=understanding.resolved_intent,
                understanding=understanding,
                recommended_offer=offer,
                offers=list(lookup.candidates),
                match_results=list(lookup.match_results),
                warnings=list(understanding.warnings),
                notices=dedupe_sourcing_notices([
                    *understanding.notices,
                    _history_notice("ONE_C_HISTORY_USED"),
                ]),
                timings={},
                ai_mode=self._current_ai_mode(understanding),
                route=route,
            )

        if source_mode == SourcingSourceMode.ONE_C_ONLY:
            has_candidates = bool(lookup.candidates)
            final_kind = "history_review" if has_candidates else "none"
            route = SourcingRouteMetadata(
                source_mode=source_mode,
                final_source_kind=final_kind,
                history_outcome=history_outcome,
                history_reason_code=lookup.reason_code or "history_unavailable",
                history_catalog_version=lookup.catalog_version,
                history_candidate_count=len(lookup.candidates),
            )
            if has_candidates:
                notice = _history_notice("ONE_C_HISTORY_REVIEW")
                review_matches = list(lookup.match_results)
                return SourcingResult(
                    intent=understanding.resolved_intent,
                    understanding=understanding,
                    recommended_offer=None,
                    review_candidate=next(
                        (item for item in review_matches if item.decision == MatchDecision.REVIEW),
                        None,
                    ),
                    offers=list(lookup.candidates),
                    match_results=review_matches,
                    warnings=list(understanding.warnings),
                    notices=dedupe_sourcing_notices([*understanding.notices, notice]),
                    ai_mode=self._current_ai_mode(understanding),
                    route=route,
                )
            notice_code = (
                "ONE_C_HISTORY_UNAVAILABLE" if history_outcome == "UNAVAILABLE"
                else "ONE_C_HISTORY_REVIEW" if history_outcome == "REVIEW"
                else "ONE_C_HISTORY_NOT_FOUND"
            )
            return SourcingResult(
                intent=understanding.resolved_intent,
                understanding=understanding,
                warnings=list(understanding.warnings),
                notices=dedupe_sourcing_notices([
                    *understanding.notices,
                    _history_notice(notice_code),
                ]),
                ai_mode=self._current_ai_mode(understanding),
                route=route,
            )

        # one_c_then_provider falls back on every non-SAFE outcome. History
        # review candidates never enter the live provider's offers or ranking.
        context = fallback_context if fallback_context is not None else {}
        if not context.get("initialized"):
            context["initialized"] = True
            try:
                context["provider"] = self.provider(provider_key)
                context["stats_calls"] = int(context.get("stats_calls", 0)) + 1
                context["catalog_version"] = self._project_catalog_version(context["provider"])
            except Exception as exc:
                context["error"] = exc
                context["circuit_open"] = True
                context["error_category"] = _provider_error_category(exc)
        provider = context.get("provider")
        catalog_version = context.get("catalog_version")
        provider_error = context.get("error")
        warnings = list(understanding.warnings)
        history_notice_codes = []
        if history_outcome == "UNAVAILABLE":
            history_notice_codes.append("ONE_C_HISTORY_UNAVAILABLE")
        elif history_outcome == "REVIEW":
            history_notice_codes.append("ONE_C_HISTORY_REVIEW")
        if context.get("circuit_open"):
            history_notice_codes.append("ONE_C_FALLBACK_SUPPRESSED")
        elif history_outcome not in {"UNAVAILABLE", "REVIEW"}:
            history_notice_codes.append("ONE_C_FALLBACK_USED")
        notices = dedupe_sourcing_notices([
            *understanding.notices,
            *(_history_notice(code) for code in history_notice_codes),
        ])
        if context.get("circuit_open"):
            result = self._provider_circuit_suppressed_result(
                understanding.resolved_intent,
                understanding,
                _safe_provider_category(
                    context.get("error_category") or _provider_error_category(provider_error)
                ),
                warnings,
                notices,
            )
        elif provider_error is not None:
            result = self._provider_failure_result(
                understanding.resolved_intent,
                understanding,
                warnings,
                notices,
                _as_provider_error(provider_error),
            )
        else:
            result = self.search_intent(
                understanding.resolved_intent,
                provider_key=provider_key,
                limit=limit,
                warnings=warnings,
                notices=notices,
                understanding=understanding,
                ai_rerank=ai_rerank,
                catalog_version=catalog_version,
            )
        fallback_failed = bool(result.timings.get("provider_error"))
        error_category = result.provider_error_category
        if error_category and _provider_error_is_project_wide(error_category):
            context["circuit_open"] = True
            context["error_category"] = error_category
        fallback_called = (
            result._provider_call_attempted
        )
        if result.provider_call_suppressed:
            fallback_status = "suppressed"
        elif fallback_failed:
            fallback_status = "error"
        elif fallback_called:
            fallback_status = "completed"
        else:
            fallback_status = "not_called"
        route = SourcingRouteMetadata(
            source_mode=source_mode,
            final_source_kind="none" if fallback_failed else "provider",
            fallback_status=fallback_status,
            history_outcome=history_outcome,
            history_reason_code=lookup.reason_code or "history_unavailable",
            history_catalog_version=lookup.catalog_version,
            history_candidate_count=len(lookup.candidates),
            fallback_called=fallback_called,
            fallback_provider_key=provider.key if provider is not None else "",
            fallback_provider_label=provider.label if provider is not None else "",
            fallback_catalog_version=catalog_version or "",
        )
        return result.model_copy(update={"route": route})

    def search_project_routed(
        self,
        rows: list[dict[str, Any]],
        *,
        source_mode: SourcingSourceMode = SourcingSourceMode.PROVIDER_ONLY,
        provider_key: str | None = None,
        limit: int = 20,
        progress: Callable[[int, int, str], None] | None = None,
        telemetry: Callable[[dict[str, Any]], None] | None = None,
        ai_rerank: bool = False,
    ) -> ProjectSourcingResult:
        mode = SourcingSourceMode(source_mode)
        if mode == SourcingSourceMode.PROVIDER_ONLY:
            # Keep the established provider-only execution path intact.
            return self.search_project(
                rows,
                provider_key=provider_key,
                limit=limit,
                progress=progress,
                telemetry=telemetry,
                ai_rerank=ai_rerank,
            )

        eligible = [
            dict(row) for row in rows
            if row.get("selected", True) is not False
            and row.get("row_type") in {"item", "component", "item_candidate"}
        ]
        total = len(eligible)
        started_project = time.perf_counter()
        if progress:
            progress(0, total, "Проверяем историю закупок 1С")
        results: list[SourcingResult] = []
        warnings: list[str] = []
        notices: list[SourcingNotice] = []
        confirmed_totals: dict[str, Decimal] = {}
        alternative_totals: dict[str, Decimal] = {}
        matched = alternatives = review = without = 0
        history_matched = provider_matched = fallback_called = history_review = history_no_match = history_unavailable = 0
        matched_unpriced = alternative_unpriced = unit_confirmation = unresolved = 0
        understanding_time = history_time = retrieval_time = matching_time = ranking_time = 0.0
        understanding_cache_hits = search_cache_hits = 0
        fallback_context: dict[str, Any] = {"initialized": False, "stats_calls": 0}
        for index, row in enumerate(eligible):
            label = _project_row_label(row)
            if progress:
                progress(index, total, f"Анализируем позицию {index + 1} из {total}: {label}")
            understanding_started = time.perf_counter()
            understanding, understanding_cache_hit = self._understand_row_result_with_cache(row)
            understanding_time += time.perf_counter() - understanding_started
            if understanding_cache_hit:
                understanding_cache_hits += 1
            lookup_started = time.perf_counter()
            lookup = self._history_lookup(understanding, limit=limit)
            history_time += time.perf_counter() - lookup_started
            if lookup.outcome == HistoryMatchOutcome.REVIEW:
                history_review += 1
            elif not lookup.available:
                history_unavailable += 1
            elif lookup.outcome == HistoryMatchOutcome.NO_MATCH:
                history_no_match += 1
            result = self._route_understanding(
                understanding,
                source_mode=mode,
                provider_key=provider_key,
                limit=limit,
                ai_rerank=ai_rerank,
                history_lookup=lookup,
                fallback_context=fallback_context,
            )
            results.append(result)
            warnings.extend(result.warnings)
            notices.extend(result.notices)
            route = result.route
            if route is not None and route.fallback_called:
                fallback_called += 1
            if result.timings.get("search_cache_hit"):
                search_cache_hits += 1
            else:
                retrieval_time += result.timings.get("retrieval_s", 0.0)
                matching_time += result.timings.get("matching_s", 0.0)
                ranking_time += result.timings.get("ai_rank_s", 0.0)

            best = result.recommended_offer
            decision = "WITHOUT_OFFERS"
            decision_match = None
            historical_safe = bool(route and route.final_source_kind == "historical_purchase")
            if historical_safe:
                matched += 1
                history_matched += 1
                decision = "HISTORY_SAFE_MATCH"
            elif not result.offers:
                without += 1
                unresolved += 1
            elif best is None:
                decision = "REVIEW"
                review += 1
                unresolved += 1
            else:
                decision_match = next(
                    (
                        item.decision for item in result.match_results
                        if (item.offer.provider, item.offer.offer_id) == (best.provider, best.offer_id)
                    ),
                    MatchDecision.REVIEW,
                )
                decision = decision_match.value
                if decision_match == MatchDecision.ALTERNATIVE:
                    alternatives += 1
                elif decision_match in {MatchDecision.MATCH, MatchDecision.LIKELY_MATCH}:
                    matched += 1
                    provider_matched += 1
                else:
                    review += 1
                    unresolved += 1
                quantity = _trusted_quantity(row)
                if quantity is None:
                    warnings.append(f"{result.intent.source_row_id}: quantity requires confirmation")
                    notices.append(SourcingNotice(
                        code="QUANTITY_REQUIRES_CONFIRMATION",
                        message="Для одной или нескольких позиций требуется подтвердить количество.",
                    ))
                elif best.price is not None and best.currency:
                    target = (
                        confirmed_totals
                        if decision_match in {MatchDecision.MATCH, MatchDecision.LIKELY_MATCH}
                        else alternative_totals
                        if decision_match == MatchDecision.ALTERNATIVE
                        else None
                    )
                    if target is not None:
                        if _units_compatible(row.get("unit"), best.price_unit):
                            target[best.currency] = target.get(best.currency, Decimal("0")) + best.price * quantity
                        else:
                            unit_confirmation += 1
                            notices.append(SourcingNotice(
                                code="PRICE_UNIT_REQUIRES_CONFIRMATION",
                                message="Для одной или нескольких позиций требуется проверить единицу цены поставщика.",
                            ))
                elif decision_match in {MatchDecision.MATCH, MatchDecision.LIKELY_MATCH}:
                    matched_unpriced += 1
                elif decision_match == MatchDecision.ALTERNATIVE:
                    alternative_unpriced += 1
            if telemetry:
                telemetry(_row_telemetry(
                    row,
                    understanding,
                    understanding_cache_hit,
                    result,
                    decision,
                    decision_match,
                    current_ai_mode=str(self.ai.cache_identity().get("mode") or "fallback"),
                ))
            if progress:
                progress(index + 1, total, f"Готово {index + 1} из {total}: {label}")

        confirmed_currencies = sorted(confirmed_totals)
        alternative_currencies = sorted(alternative_totals)
        if len(confirmed_currencies) > 1 or len(alternative_currencies) > 1:
            warnings.append("В проекте несколько валют; итог не суммировался в одну сумму")
            notices.append(SourcingNotice(
                code="MULTIPLE_CURRENCIES",
                message="В проекте несколько валют; итоговые суммы показаны раздельно и не суммируются.",
            ))
        confirmed_total = confirmed_totals[confirmed_currencies[0]] if len(confirmed_currencies) == 1 else None
        alternative_total = alternative_totals[alternative_currencies[0]] if len(alternative_currencies) == 1 else None
        provider = fallback_context.get("provider")
        catalog_version = str(fallback_context.get("catalog_version") or "")
        return ProjectSourcingResult(
            positions_total=total,
            positions_processed=len(results),
            positions_matched=matched,
            positions_alternatives=alternatives,
            positions_review=review,
            positions_without_offers=without,
            source_mode=mode,
            positions_history_matched=history_matched,
            positions_provider_matched=provider_matched,
            positions_fallback_called=fallback_called,
            positions_history_review=history_review,
            positions_history_no_match=history_no_match,
            positions_history_unavailable=history_unavailable,
            confirmed_total=confirmed_total,
            confirmed_totals=confirmed_totals,
            confirmed_currency=confirmed_currencies[0] if len(confirmed_currencies) == 1 else None,
            alternative_total=alternative_total,
            alternative_totals=alternative_totals,
            alternative_currency=alternative_currencies[0] if len(alternative_currencies) == 1 else None,
            matched_unpriced_count=matched_unpriced,
            alternative_unpriced_count=alternative_unpriced,
            unit_confirmation_count=unit_confirmation,
            unresolved_count=unresolved,
            estimated_total=confirmed_total,
            currency=confirmed_currencies[0] if len(confirmed_currencies) == 1 else None,
            estimated_totals=confirmed_totals,
            warnings=list(dict.fromkeys(warnings)),
            notices=dedupe_sourcing_notices(notices),
            results=results,
            timings={
                "total_s": round(time.perf_counter() - started_project, 6),
                "understanding_s": round(understanding_time, 6),
                "history_lookup_s": round(history_time, 6),
                "retrieval_s": round(retrieval_time, 6),
                "matching_s": round(matching_time, 6),
                "ai_rank_s": round(ranking_time, 6),
                "understanding_cache_hits": float(understanding_cache_hits),
                "search_cache_hits": float(search_cache_hits),
                "provider_stats_calls": float(fallback_context.get("stats_calls", 0)),
            },
            provider_key=provider.key if provider is not None else "",
            provider_label=provider.label if provider is not None else "",
            catalog_version=catalog_version,
        )

    def search_intent(
        self,
        intent: ProductIntent,
        *,
        provider_key: str | None = None,
        limit: int = 20,
        warnings: list[str] | None = None,
        notices: list[SourcingNotice] | None = None,
        understanding: ProductUnderstandingResult | None = None,
        ai_rerank: bool = True,
        catalog_version: str | None = None,
    ) -> SourcingResult:
        provider = self.provider(provider_key)
        cache_policy = get_provider_cache_policy(provider)
        if catalog_version is None:
            try:
                stats = self._search_provider_stats(provider)
                runtime_state = normalize_provider_runtime_state(stats)
                if runtime_state.reachable is False:
                    raise SourcingProviderError(
                        runtime_state.error or "Поставщик недоступен",
                        category="health_error",
                    )
                catalog_version = runtime_state.catalog_version
            except (SourcingProviderError, ValueError) as exc:
                return self._provider_failure_result(intent, understanding, warnings, notices, exc)
            except Exception as exc:
                return self._provider_failure_result(
                    intent,
                    understanding,
                    warnings,
                    notices,
                    _as_provider_error(exc),
                )
        # v2 stores only retrieval plus deterministic evaluation. Old entries
        # may contain request-local AI ranking and must not be read as a base.
        cache_key = f"search:v2:{provider.key}:{catalog_version}:{intent.fingerprint}:{max(1, min(int(limit), 100))}"
        if cache_policy.cache_search_results:
            cached = self.cache.get(cache_key)
            if cached is not None:
                return self._compose_cached_result(
                    cached, understanding, warnings, notices, ai_rerank=ai_rerank,
                )
        started = time.perf_counter()
        try:
            offers = provider.search(intent, limit=limit)
        except (SourcingProviderError, ValueError) as exc:
            return self._provider_failure_result(
                intent, understanding, warnings, notices, exc,
                provider_call_attempted=True,
            )
        except Exception as exc:
            return self._provider_failure_result(
                intent,
                understanding,
                warnings,
                notices,
                _as_provider_error(exc),
                provider_call_attempted=True,
            )
        retrieval_time = time.perf_counter() - started
        matching_started = time.perf_counter()
        offers, conflicting_identities = _canonicalize_provider_offers(offers)
        match_results = self.matcher.match(intent, offers)
        match_results = _match_provider_identity_conflicts(
            match_results,
            conflicting_identities,
        )
        matching_time = time.perf_counter() - matching_started
        current_warnings = list(warnings or [])
        current_notices = list(notices or [])
        if conflicting_identities:
            current_warnings.append(_PROVIDER_IDENTITY_CONFLICT_MESSAGE)
            current_notices.append(_provider_identity_conflict_notice())
        result = SourcingResult(
            intent=intent,
            understanding=understanding,
            recommended_offer=recommended_offer(match_results),
            review_candidate=review_candidate([
                item for item in match_results
                if (item.offer.provider, item.offer.offer_id) not in conflicting_identities
            ]),
            offers=offers,
            match_results=match_results,
            warnings=list(dict.fromkeys(current_warnings)),
            notices=dedupe_sourcing_notices(current_notices),
            timings={
                "retrieval_s": round(retrieval_time, 6),
                "matching_s": round(matching_time, 6),
                "ai_rank_s": 0.0,
                "search_cache_hit": 0.0,
            },
            ai_mode=self._current_ai_mode(understanding),
        )
        result._provider_call_attempted = True
        if cache_policy.cache_search_results:
            # Catalog offers and deterministic match facts are reusable. Audit
            # Provenance, parser warnings and notices belong to the current response only.
            self.cache.set(
                cache_key,
                result.model_copy(update={
                    "understanding": None,
                    "warnings": [],
                    "notices": [],
                    "ai_mode": "fallback",
                }),
            )
        result = self._apply_request_local_ranking(result, ai_rerank=ai_rerank)
        result._provider_call_attempted = True
        return result

    @staticmethod
    def _current_ai_mode(understanding: ProductUnderstandingResult | None) -> str:
        return understanding.mode if understanding is not None else "fallback"

    def _provider_failure_result(
        self,
        intent: ProductIntent,
        understanding: ProductUnderstandingResult | None,
        warnings: list[str] | None,
        notices: list[SourcingNotice] | None,
        exc: ValueError,
        *,
        provider_call_attempted: bool = False,
    ) -> SourcingResult:
        result = SourcingResult(
            intent=intent,
            understanding=understanding,
            warnings=list(dict.fromkeys([_safe_provider_warning(exc), *(warnings or [])])),
            notices=dedupe_sourcing_notices([
                *(notices or []),
                _provider_notice(exc),
            ]),
            timings={"provider_error": 1.0, "search_cache_hit": 0.0},
            ai_mode=self._current_ai_mode(understanding),
            provider_error_category=_safe_provider_category(_provider_error_category(exc)),
        )
        result._provider_call_attempted = provider_call_attempted
        return result

    def _provider_circuit_suppressed_result(
        self,
        intent: ProductIntent,
        understanding: ProductUnderstandingResult | None,
        category: str,
        warnings: list[str] | None = None,
        notices: list[SourcingNotice] | None = None,
    ) -> SourcingResult:
        return SourcingResult(
            intent=intent,
            understanding=understanding,
            warnings=list(dict.fromkeys([
                *(warnings or []),
                "Поиск у поставщика пропущен: поставщик уже недоступен в рамках этого проекта.",
            ])),
            notices=dedupe_sourcing_notices([
                *(notices or []),
                SourcingNotice(
                    code="PROJECT_PROVIDER_CIRCUIT_OPEN",
                    severity="warning",
                    message=(
                        "Поиск у поставщика для этой позиции не выполнялся, "
                        "поскольку поставщик уже недоступен в рамках проекта."
                    ),
                ),
            ]),
            timings={"provider_error": 1.0, "search_cache_hit": 0.0},
            ai_mode=self._current_ai_mode(understanding),
            provider_error_category=_safe_provider_category(category),
            provider_call_suppressed=True,
        )

    def _compose_cached_result(
        self,
        cached: SourcingResult,
        understanding: ProductUnderstandingResult | None,
        warnings: list[str] | None,
        notices: list[SourcingNotice] | None,
        *,
        ai_rerank: bool,
    ) -> SourcingResult:
        # Deliberately overwrite any legacy cached understanding/ai_mode too:
        # old cache entries must not leak stale parser provenance.
        offers, conflicting_identities = _canonicalize_provider_offers(cached.offers)
        matches = _match_provider_identity_conflicts(
            self.matcher.match(cached.intent, offers),
            conflicting_identities,
        )
        merged_warnings = list(dict.fromkeys([
            *(warnings or []),
            "Результат взят из актуального cache каталога",
            *([_PROVIDER_IDENTITY_CONFLICT_MESSAGE] if conflicting_identities else []),
        ]))
        merged_notices = dedupe_sourcing_notices([
            *(notices or []),
            *([_provider_identity_conflict_notice()] if conflicting_identities else []),
            SourcingNotice(
                code="CATALOG_CACHE_HIT",
                severity="info",
                message="Результат взят из актуального cache каталога",
                user_visible=False,
            ),
        ])
        result = cached.model_copy(update={
            "understanding": understanding,
            "offers": offers,
            "match_results": matches,
            "recommended_offer": recommended_offer(matches),
            "review_candidate": review_candidate([
                item for item in matches
                if (item.offer.provider, item.offer.offer_id) not in conflicting_identities
            ]),
            "ai_mode": self._current_ai_mode(understanding),
            "warnings": merged_warnings,
            "notices": merged_notices,
            "timings": {**cached.timings, "search_cache_hit": 1.0},
        })
        result._provider_call_attempted = False
        return self._apply_request_local_ranking(result, ai_rerank=ai_rerank)

    def _apply_request_local_ranking(
        self,
        result: SourcingResult,
        *,
        ai_rerank: bool,
    ) -> SourcingResult:
        """Apply optional presentation ranking to the current response only."""

        if not ai_rerank:
            return result
        if any(notice.code == "PROVIDER_IDENTITY_CONFLICT" for notice in result.notices):
            return result
        if sum(item.decision != MatchDecision.REJECT for item in result.match_results) < 2:
            return result
        started = time.perf_counter()
        try:
            ranking_result = self.ai.rank_matches(result.intent, result.match_results)
        except Exception:
            ranked_matches = result.match_results
            ranking_warnings = [
                "AI-ранжирование недоступно — сохранены детерминированные результаты кандидатов."
            ]
            ranking_notices = [SourcingNotice(
                code="AI_UNAVAILABLE",
                message="AI ранжирование временно недоступно — сохранён детерминированный результат.",
            )]
        else:
            try:
                if isinstance(ranking_result, SourcingRankingResult):
                    ranked_matches = ranking_result.matches
                    ranking_warnings = ranking_result.warnings
                    ranking_notices = ranking_result.notices
                else:
                    # Compatibility for injected legacy adapters using the
                    # original two-value tuple contract.
                    ranked_matches, ranking_warnings, *extra_notices = ranking_result
                    ranking_notices = list(extra_notices[0]) if extra_notices else []
                if not self._valid_ai_ranked_candidates(result.match_results, ranked_matches):
                    raise ValueError("AI ranking changed the deterministic candidates")
                if not isinstance(ranking_warnings, list) or not all(
                    isinstance(item, str) for item in ranking_warnings
                ):
                    raise ValueError("AI ranking warnings are invalid")
                if not isinstance(ranking_notices, list) or not all(
                    isinstance(item, SourcingNotice) for item in ranking_notices
                ):
                    raise ValueError("AI ranking notices are invalid")
            except Exception:
                ranked_matches = result.match_results
                ranking_warnings = [
                    "AI вернул некорректное ранжирование — сохранены детерминированные результаты кандидатов."
                ]
                ranking_notices = [SourcingNotice(
                    code="AI_INVALID_RESPONSE",
                    message="AI вернул некорректное ранжирование — сохранён детерминированный результат.",
                )]

        rank_by_identity = {
            (item.offer.provider, item.offer.offer_id): item
            for item in ranked_matches
        }
        recommended = result.recommended_offer
        if recommended is not None:
            recommended = rank_by_identity.get(
                (recommended.provider, recommended.offer_id),
                None,
            )
            recommended = recommended.offer if recommended is not None else result.recommended_offer
        review = result.review_candidate
        if review is not None:
            review = rank_by_identity.get(
                (review.offer.provider, review.offer.offer_id),
                review,
            )

        return result.model_copy(update={
            "match_results": ranked_matches,
            # The identity recommendation remains the deterministic one; only
            # its rank/evidence snapshot is refreshed for this response.
            "recommended_offer": recommended,
            "review_candidate": review,
            "warnings": list(dict.fromkeys([*result.warnings, *ranking_warnings])),
            "notices": dedupe_sourcing_notices([*result.notices, *ranking_notices]),
            "timings": {
                **result.timings,
                "ai_rank_s": round(time.perf_counter() - started, 6),
            },
        })

    @staticmethod
    def _valid_ai_ranked_candidates(
        deterministic_matches,
        ranked_matches,
    ) -> bool:
        """Allow only a permutation and AI evidence over the same facts."""

        if not isinstance(ranked_matches, list):
            return False
        deterministic_by_identity = {}
        ranked_by_identity = {}
        for target, matches in (
            (deterministic_by_identity, deterministic_matches),
            (ranked_by_identity, ranked_matches),
        ):
            for match in matches:
                if not isinstance(match, MatchResult):
                    return False
                identity = (match.offer.provider, match.offer.offer_id)
                if identity in target:
                    return False
                target[identity] = match
        if deterministic_by_identity.keys() != ranked_by_identity.keys():
            return False
        for identity, deterministic in deterministic_by_identity.items():
            ranked = ranked_by_identity[identity]
            if ranked.model_dump(mode="json", exclude={"rank", "ai_evidence"}) != deterministic.model_dump(
                mode="json",
                exclude={"rank", "ai_evidence"},
            ):
                return False
        return True

    def search_project(
        self,
        rows: list[dict[str, Any]],
        *,
        provider_key: str | None = None,
        limit: int = 20,
        progress: Callable[[int, int, str], None] | None = None,
        telemetry: Callable[[dict[str, Any]], None] | None = None,
        catalog_version: str | None = None,
        ai_rerank: bool = False,
        provider_selection: ProviderSelection | None = None,
        provider_runner: ProviderRunner | None = None,
        execution_scope: ProviderExecutionScope | None = None,
    ) -> ProjectSourcingResult:
        if provider_selection is not None:
            return self.search_project_provider_selection(
                rows,
                selection=provider_selection,
                limit=limit,
                progress=progress,
                telemetry=telemetry,
                provider_runner=provider_runner,
                execution_scope=execution_scope,
            )
        eligible = [
            dict(row) for row in rows
            if row.get("selected", True) is not False
            and row.get("row_type") in {"item", "component", "item_candidate"}
        ]
        total = len(eligible)
        started_project = time.perf_counter()
        provider = self.provider(provider_key)
        project_circuit_error: Exception | None = None
        if catalog_version is None:
            try:
                catalog_version = self._project_catalog_version(provider)
            except Exception as exc:
                project_circuit_error = exc
                catalog_version = ""
        if progress:
            progress(0, total, "Проверяем каталог предложений")
        results: list[SourcingResult] = []
        warnings: list[str] = []
        notices: list[SourcingNotice] = []
        confirmed_totals: dict[str, Decimal] = {}
        alternative_totals: dict[str, Decimal] = {}
        matched = alternatives = review = without = 0
        matched_unpriced = alternative_unpriced = unit_confirmation = unresolved = 0
        understanding_time = retrieval_time = matching_time = ranking_time = 0.0
        understanding_cache_hits = search_cache_hits = 0
        for index, row in enumerate(eligible):
            label = _project_row_label(row)
            if progress:
                progress(index, total, f"Анализируем позицию {index + 1} из {total}: {label}")
            understanding_started = time.perf_counter()
            understanding, understanding_cache_hit = self._understand_row_result_with_cache(row)
            understanding_time += time.perf_counter() - understanding_started
            if understanding_cache_hit:
                understanding_cache_hits += 1
            if project_circuit_error is not None:
                result = self._provider_circuit_suppressed_result(
                    understanding.resolved_intent,
                    understanding,
                    _safe_provider_category(_provider_error_category(project_circuit_error)),
                    list(understanding.warnings),
                    list(understanding.notices),
                )
            else:
                try:
                    result = self.search_intent(
                        understanding.resolved_intent,
                        provider_key=provider_key,
                        limit=limit,
                        warnings=list(understanding.warnings),
                        notices=list(understanding.notices),
                        understanding=understanding,
                        ai_rerank=ai_rerank,
                        catalog_version=catalog_version,
                    )
                except ValueError as exc:
                    result = self._provider_failure_result(
                        understanding.resolved_intent,
                        understanding,
                        list(understanding.warnings),
                        list(understanding.notices),
                        exc,
                    )
                if (
                    result.provider_error_category
                    and _provider_error_is_project_wide(result.provider_error_category)
                ):
                    project_circuit_error = SourcingProviderError(
                        "Поставщик недоступен в рамках этого проекта",
                        category=result.provider_error_category,
                    )
            results.append(result)
            warnings.extend(result.warnings)
            notices.extend(result.notices)
            if result.timings.get("search_cache_hit"):
                search_cache_hits += 1
            else:
                retrieval_time += result.timings.get("retrieval_s", 0.0)
                matching_time += result.timings.get("matching_s", 0.0)
                ranking_time += result.timings.get("ai_rank_s", 0.0)
            best = result.recommended_offer
            decision = "WITHOUT_OFFERS"
            decision_match = None
            if not result.offers:
                without += 1
                unresolved += 1
            elif best is None:
                decision = "REVIEW"
                review += 1
                unresolved += 1
            else:
                decision_match = next(
                    (
                        item.decision for item in result.match_results
                        if (item.offer.provider, item.offer.offer_id) == (best.provider, best.offer_id)
                    ),
                    MatchDecision.REVIEW,
                )
                decision = decision_match.value
                if decision_match == MatchDecision.ALTERNATIVE:
                    alternatives += 1
                elif decision_match in {MatchDecision.MATCH, MatchDecision.LIKELY_MATCH}:
                    matched += 1
                else:
                    review += 1
                    unresolved += 1
                quantity = _trusted_quantity(row)
                if quantity is None:
                    warnings.append(f"{result.intent.source_row_id}: quantity requires confirmation")
                    notices.append(SourcingNotice(
                        code="QUANTITY_REQUIRES_CONFIRMATION",
                        message="Для одной или нескольких позиций требуется подтвердить количество.",
                    ))
                elif best.price is not None and best.currency:
                    target = (
                        confirmed_totals
                        if decision_match in {MatchDecision.MATCH, MatchDecision.LIKELY_MATCH}
                        else alternative_totals
                        if decision_match == MatchDecision.ALTERNATIVE
                        else None
                    )
                    if target is not None:
                        if _units_compatible(row.get("unit"), best.price_unit):
                            target[best.currency] = target.get(best.currency, Decimal("0")) + best.price * quantity
                        else:
                            unit_confirmation += 1
                            notices.append(SourcingNotice(
                                code="PRICE_UNIT_REQUIRES_CONFIRMATION",
                                message="Для одной или нескольких позиций требуется проверить единицу цены поставщика.",
                            ))
                elif decision_match in {MatchDecision.MATCH, MatchDecision.LIKELY_MATCH}:
                    matched_unpriced += 1
                elif decision_match == MatchDecision.ALTERNATIVE:
                    alternative_unpriced += 1
            if telemetry:
                telemetry(_row_telemetry(
                    row,
                    understanding,
                    understanding_cache_hit,
                    result,
                    decision,
                    decision_match,
                    current_ai_mode=str(self.ai.cache_identity().get("mode") or "fallback"),
                ))
            if progress:
                progress(index + 1, total, f"Готово {index + 1} из {total}: {label}")
        confirmed_currencies = sorted(confirmed_totals)
        alternative_currencies = sorted(alternative_totals)
        if len(confirmed_currencies) > 1 or len(alternative_currencies) > 1:
            warnings.append("В проекте несколько валют; итог не суммировался в одну сумму")
            notices.append(SourcingNotice(
                code="MULTIPLE_CURRENCIES",
                message="В проекте несколько валют; итоговые суммы показаны раздельно и не суммируются.",
            ))
        confirmed_total = (
            confirmed_totals[confirmed_currencies[0]]
            if len(confirmed_currencies) == 1
            else None
        )
        alternative_total = (
            alternative_totals[alternative_currencies[0]]
            if len(alternative_currencies) == 1
            else None
        )
        return ProjectSourcingResult(
            positions_total=len(eligible),
            positions_processed=len(results),
            positions_matched=matched,
            positions_alternatives=alternatives,
            positions_review=review,
            positions_without_offers=without,
            confirmed_total=confirmed_total,
            confirmed_totals=confirmed_totals,
            confirmed_currency=(confirmed_currencies[0] if len(confirmed_currencies) == 1 else None),
            alternative_total=alternative_total,
            alternative_totals=alternative_totals,
            alternative_currency=(alternative_currencies[0] if len(alternative_currencies) == 1 else None),
            matched_unpriced_count=matched_unpriced,
            alternative_unpriced_count=alternative_unpriced,
            unit_confirmation_count=unit_confirmation,
            unresolved_count=unresolved,
            # Compatibility: estimated_total is the confirmed subtotal only.
            estimated_total=confirmed_total,
            currency=(confirmed_currencies[0] if len(confirmed_currencies) == 1 else None),
            estimated_totals=confirmed_totals,
            warnings=list(dict.fromkeys(warnings)),
            notices=dedupe_sourcing_notices(notices),
            results=results,
            timings={
                "total_s": round(time.perf_counter() - started_project, 6),
                "understanding_s": round(understanding_time, 6),
                "retrieval_s": round(retrieval_time, 6),
                "matching_s": round(matching_time, 6),
                "ai_rank_s": round(ranking_time, 6),
                "understanding_cache_hits": float(understanding_cache_hits),
                "search_cache_hits": float(search_cache_hits),
                "provider_stats_calls": 1.0,
            },
            provider_key=provider.key,
            provider_label=provider.label,
            catalog_version=catalog_version,
        )

    def search_project_provider_selection(
        self,
        rows: list[dict[str, Any]],
        *,
        selection: ProviderSelection,
        limit: int = 20,
        progress: Callable[[int, int, str], None] | None = None,
        telemetry: Callable[[dict[str, Any]], None] | None = None,
        provider_runner: ProviderRunner | None = None,
        execution_scope: ProviderExecutionScope | None = None,
    ) -> ProjectSourcingResult:
        """Evaluate a selected set through outcome-native execution and M6A/B."""
        eligible = [
            dict(row) for row in rows
            if row.get("selected", True) is not False
            and row.get("row_type") in {"item", "component", "item_candidate"}
        ]
        total = len(eligible)
        scope = execution_scope or ProviderExecutionScope(execution_scope_id=uuid.uuid4().hex)
        started_project = time.perf_counter()
        if progress:
            progress(0, total, "Готовим выбранных поставщиков")
        results: list[SourcingResult] = []
        warnings: list[str] = []
        notices: list[SourcingNotice] = []
        confirmed_totals: dict[str, Decimal] = {}
        alternative_totals: dict[str, Decimal] = {}
        matched = alternatives = review = without = 0
        matched_unpriced = alternative_unpriced = unit_confirmation = unresolved = 0
        understanding_time = retrieval_time = matching_time = 0.0

        for index, row in enumerate(eligible):
            if progress:
                progress(index, total, f"Анализируем позицию {index + 1} из {total}: {_project_row_label(row)}")
            understanding_started = time.perf_counter()
            understanding, _cache_hit = self._understand_row_result_with_cache(row)
            understanding_time += time.perf_counter() - understanding_started
            evaluation_started = time.perf_counter()
            try:
                result = self.search_intent_provider_selection(
                    understanding.resolved_intent,
                    selection=selection,
                    limit=limit,
                    execution_scope=scope,
                    provider_runner=provider_runner,
                    understanding=understanding,
                )
            except Exception:
                # Keep a provider or matching fault local to this row. Do not
                # let one provider's error discard other completed positions.
                result = SourcingResult(
                    intent=understanding.resolved_intent,
                    understanding=understanding,
                    warnings=list(understanding.warnings),
                    notices=list(understanding.notices),
                    ai_mode=understanding.mode,
                    route=SourcingRouteMetadata(
                        source_mode=SourcingSourceMode.PROVIDER_ONLY,
                        final_source_kind="none",
                        fallback_status="error",
                    ),
                )
                notices.append(SourcingNotice(
                    code="PROVIDER_SELECTION_ROW_FAILED",
                    message="Не удалось безопасно завершить подбор одной из позиций.",
                ))
            evaluation_time = time.perf_counter() - evaluation_started
            retrieval_time += result.timings.get("retrieval_s", 0.0)
            matching_time += max(0.0, evaluation_time - result.timings.get("retrieval_s", 0.0))
            results.append(result)
            warnings.extend(result.warnings)
            notices.extend(result.notices)

            best = result.recommended_offer
            selected_match = next((
                item for item in result.match_results
                if best is not None and item.offer.provider == best.provider and item.offer.offer_id == best.offer_id
            ), None)
            if not result.offers:
                without += 1
                unresolved += 1
            elif best is None or selected_match is None:
                review += 1
                unresolved += 1
            elif selected_match.decision == MatchDecision.ALTERNATIVE:
                alternatives += 1
            elif selected_match.decision in {MatchDecision.MATCH, MatchDecision.LIKELY_MATCH}:
                matched += 1
            else:
                review += 1
                unresolved += 1

            if best is not None and selected_match is not None:
                quantity = _trusted_quantity(row)
                if quantity is None:
                    warnings.append(f"{result.intent.source_row_id}: quantity requires confirmation")
                    notices.append(SourcingNotice(
                        code="QUANTITY_REQUIRES_CONFIRMATION",
                        message="Для одной или нескольких позиций требуется подтвердить количество.",
                    ))
                elif selected_match.decision in {MatchDecision.MATCH, MatchDecision.LIKELY_MATCH}:
                    # The recommendation is produced only by the commercial
                    # selector, which requires complete evidence for its cohort.
                    if best.price is None or not best.currency:
                        matched_unpriced += 1
                    elif _units_compatible(row.get("unit"), best.price_unit):
                        confirmed_totals[best.currency] = confirmed_totals.get(best.currency, Decimal("0")) + best.price * quantity
                    else:
                        unit_confirmation += 1
                        notices.append(SourcingNotice(
                            code="PRICE_UNIT_REQUIRES_CONFIRMATION",
                            message="Для одной или нескольких позиций требуется проверить единицу цены поставщика.",
                        ))
                elif selected_match.decision == MatchDecision.ALTERNATIVE:
                    if best.price is None or not best.currency:
                        alternative_unpriced += 1
                    elif _units_compatible(row.get("unit"), best.price_unit):
                        alternative_totals[best.currency] = alternative_totals.get(best.currency, Decimal("0")) + best.price * quantity

            if telemetry:
                telemetry(_row_telemetry(
                    row, understanding, False, result,
                    selected_match.decision.value if selected_match else ("REVIEW" if result.offers else "WITHOUT_OFFERS"),
                    selected_match.decision if selected_match else None,
                    current_ai_mode=str(self.ai.cache_identity().get("mode") or "fallback"),
                ))
            if progress:
                progress(index + 1, total, f"Готово {index + 1} из {total}: {_project_row_label(row)}")

        confirmed_currencies = sorted(confirmed_totals)
        alternative_currencies = sorted(alternative_totals)
        if len(confirmed_currencies) > 1 or len(alternative_currencies) > 1:
            notices.append(SourcingNotice(
                code="MULTIPLE_CURRENCIES",
                message="В проекте несколько валют; итоговые суммы показаны раздельно и не суммируются.",
            ))
        confirmed_total = confirmed_totals[confirmed_currencies[0]] if len(confirmed_currencies) == 1 else None
        alternative_total = alternative_totals[alternative_currencies[0]] if len(alternative_currencies) == 1 else None
        labels = {
            "etm_ipro": "ЭТМ iPRO", "vseinstrumenti": "ВсеИнструменты.ru",
            "tstn": "ТЕХНОНИКОЛЬ", "lemana_b2b": "Лемана ПРО",
        }
        return ProjectSourcingResult(
            positions_total=total,
            positions_processed=len(results),
            positions_matched=matched,
            positions_alternatives=alternatives,
            positions_review=review,
            positions_without_offers=without,
            positions_provider_matched=matched,
            confirmed_total=confirmed_total,
            confirmed_totals=confirmed_totals,
            confirmed_currency=confirmed_currencies[0] if len(confirmed_currencies) == 1 else None,
            alternative_total=alternative_total,
            alternative_totals=alternative_totals,
            alternative_currency=alternative_currencies[0] if len(alternative_currencies) == 1 else None,
            matched_unpriced_count=matched_unpriced,
            alternative_unpriced_count=alternative_unpriced,
            unit_confirmation_count=unit_confirmation,
            unresolved_count=unresolved,
            estimated_total=confirmed_total,
            currency=confirmed_currencies[0] if len(confirmed_currencies) == 1 else None,
            estimated_totals=confirmed_totals,
            warnings=list(dict.fromkeys(warnings)),
            notices=dedupe_sourcing_notices(notices),
            results=results,
            timings={
                "total_s": round(time.perf_counter() - started_project, 6),
                "understanding_s": round(understanding_time, 6),
                "retrieval_s": round(retrieval_time, 6),
                "matching_s": round(matching_time, 6),
                "ai_rank_s": 0.0,
            },
            provider_label=" · ".join(labels.get(key, key) for key in selection.provider_keys),
            provider_keys=list(selection.provider_keys),
        )

    def _project_catalog_version(self, provider: SourcingProvider) -> str:
        try:
            stats = self._search_provider_stats(provider)
        except SourcingProviderError:
            raise
        except Exception as exc:
            raise SourcingProviderError(
                "Проверка каталога поставщика не выполнена",
                category="health_error",
            ) from exc
        runtime_state = normalize_provider_runtime_state(stats)
        if runtime_state.reachable is False:
            raise SourcingProviderError(
                runtime_state.error or "Поставщик недоступен",
                category="health_error",
            )
        return runtime_state.catalog_version

    @staticmethod
    def _search_provider_stats(provider: SourcingProvider) -> object:
        """Read freshness metadata only inside an explicitly started search."""

        search_stats_method = getattr(provider, "search_stats", None)
        if callable(search_stats_method):
            return search_stats_method()
        stats_method = getattr(provider, "stats", None)
        return stats_method() if callable(stats_method) else {}

    def public_config(self) -> dict[str, Any]:
        active = self.provider()
        ai = self.ai.public_config()
        provider_rows = []
        stats_by_key: dict[str, SourcingProviderRuntimeState] = {}
        for provider in self.providers.values():
            provider_state = self._safe_stats(provider)
            stats_by_key[provider.key] = provider_state
            provider_rows.append(
                {
                    "key": provider.key,
                    "label": provider.label,
                    "catalog_item_count": provider_state.item_count,
                    "configured": provider_state.configured,
                    "capabilities": get_provider_capabilities(provider).model_dump(mode="json"),
                    "reachable": provider_state.reachable,
                    **(
                        {"error": provider_state.error}
                        if provider_state.error
                        else {}
                    ),
                }
            )
        return {
            "provider": {
                "key": active.key,
                "label": active.label,
                "capabilities": get_provider_capabilities(active).model_dump(mode="json"),
            },
            "providers": provider_rows,
            "catalog_item_count": stats_by_key.get(
                active.key,
                SourcingProviderRuntimeState(),
            ).item_count,
            "ai_available": ai["available"],
            "ai": ai,
        }

    @staticmethod
    def _safe_stats(provider: SourcingProvider) -> SourcingProviderRuntimeState:
        try:
            stats_method = getattr(provider, "stats", None)
            if not callable(stats_method):
                return SourcingProviderRuntimeState()
            stats = stats_method()
            return normalize_provider_runtime_state(stats)
        except Exception:
            return SourcingProviderRuntimeState(
                configured=True,
                reachable=False,
                catalog_version="unavailable",
                error="Проверка каталога поставщика не выполнена",
            )

    def health(self) -> dict[str, Any]:
        return {"ai": self.ai.public_config()}

    def _intent_cache_key(self, row: dict[str, Any]) -> str:
        # These are the supported source aliases consumed by
        # build_fallback_intent/understand_with_audit. Keep aliases distinct so
        # changing one source-owned identifier cannot reuse another's intent.
        payload = {
            key: row.get(key, "")
            for key in (
                "id", "source_row_id", "source_text", "page", "source_row", "name", "title",
                "type_mark", "model", "code", "article", "manufacturer", "unit", "quantity", "note",
            )
        }
        identity = {
            "cache_revision": "v2",
            "source": payload,
            "parser": self.ai.cache_identity(),
        }
        encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, default=str)
        return "intent:v2:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _trusted_quantity(row: dict[str, Any]) -> Decimal | None:
    raw = str(row.get("quantity") or "").strip()
    if not raw or row.get("quantity_trusted") is False:
        return None
    if row.get("status") in {"review", "unrecognized"}:
        return None
    try:
        value = Decimal(raw.replace(",", "."))
    except Exception:
        return None
    return value if value.is_finite() and value >= 0 else None


def _project_row_label(row: dict[str, Any]) -> str:
    for key in ("name", "type_mark", "model", "source_text", "id"):
        value = " ".join(str(row.get(key) or "").split())
        if value:
            return value[:120]
    return "без названия"


def _safe_provider_warning(exc: ValueError) -> str:
    message = " ".join(str(getattr(exc, "public_message", "") or str(exc)).split())
    lowered = message.casefold()
    if not message or len(message) > 240 or any(
        marker in lowered for marker in ("api-key", "authorization", "secret", "token", "password")
    ):
        message = "провайдер не вернул предложения"
    return f"Ошибка поиска: {message}"


def _provider_error_category(exc: Exception | None) -> str:
    category = str(getattr(exc, "category", "") or "provider_error").strip().casefold()
    return _safe_provider_category(category)


def _safe_provider_category(value: Any) -> str:
    category = str(value or "provider_error").strip().casefold()
    if not category or len(category) > 80 or not all(
        char.isascii() and (char.isalnum() or char in "_-") for char in category
    ):
        return "provider_error"
    return category


def _provider_error_is_project_wide(category: str) -> bool:
    # Only this explicitly typed category describes a bad individual search
    # request. Unknown categories fail closed for the rest of this project.
    return _safe_provider_category(category) != "invalid_request"


def _history_notice(code: str) -> SourcingNotice:
    messages = {
        "ONE_C_HISTORY_USED": "Использована историческая закупка 1С; текущая доступность не подтверждена.",
        "ONE_C_FALLBACK_USED": "В истории 1С нет безопасно подтверждённого совпадения; выполнен поиск у выбранного поставщика.",
        "ONE_C_FALLBACK_SUPPRESSED": "В истории 1С нет безопасно подтверждённого совпадения; обращение к поставщику пропущено, поскольку поставщик уже недоступен в рамках текущего подбора.",
        "ONE_C_HISTORY_UNAVAILABLE": "История закупок 1С недоступна.",
        "ONE_C_HISTORY_REVIEW": "В истории 1С найдены варианты, требующие проверки.",
        "ONE_C_HISTORY_NOT_FOUND": "В истории 1С не найдено подходящей позиции.",
    }
    return SourcingNotice(
        code=code,
        severity="info" if code in {"ONE_C_HISTORY_USED", "ONE_C_FALLBACK_USED"} else "warning",
        message=messages.get(code, "Состояние истории закупок 1С требует проверки."),
    )


def _as_provider_error(exc: Exception) -> SourcingProviderError:
    if isinstance(exc, SourcingProviderError):
        return exc
    return SourcingProviderError(
        "Поставщик не вернул предложения",
        category="provider_error",
    )


def _provider_notice(_exc: ValueError) -> SourcingNotice:
    """Return a safe actionable notice without exposing provider internals."""

    return SourcingNotice(
        code="PROVIDER_ERROR",
        message=(
            "Не удалось получить предложения от поставщика. "
            "Проверьте доступность каталога или повторите поиск."
        ),
    )


def _row_telemetry(
    row: dict[str, Any],
    understanding: ProductUnderstandingResult,
    understanding_cache_hit: bool,
    result: SourcingResult,
    decision: str,
    decision_match: MatchDecision | None,
    *,
    current_ai_mode: str,
) -> dict[str, Any]:
    match = None
    if decision_match in {
        MatchDecision.MATCH,
        MatchDecision.LIKELY_MATCH,
        MatchDecision.ALTERNATIVE,
    } and result.recommended_offer is not None:
        match = next(
            (
                item for item in result.match_results
                if item.offer.offer_id == result.recommended_offer.offer_id
            ),
            None,
        )
    elif decision == MatchDecision.REVIEW.value:
        match = result.review_candidate
    kind = _understanding_provenance_kind(
        understanding,
        understanding_cache_hit,
        current_ai_mode=current_ai_mode,
    )
    provenance = understanding.provenance
    deterministic_evidence = match.deterministic_evidence if match else {}
    preferred = deterministic_evidence.get("preferred_differences", [])
    if not isinstance(preferred, (list, tuple, set)):
        preferred = []
    return {
        "source_row_id": understanding.resolved_intent.source_row_id,
        "source_page": row.get("page"),
        "source_row": row.get("source_row") if row.get("source_row") not in (None, "") else row.get("source_row_index"),
        "intent_fingerprint": understanding.resolved_intent.fingerprint,
        "ai_mode": understanding.mode,
        "understanding_cache_hit": understanding_cache_hit,
        "understanding_provenance": {
            "kind": kind,
            "provider": provenance.provider,
            "model": provenance.model,
            "parser_revision": provenance.parser_revision,
            "latency_ms": provenance.latency_ms,
        },
        "search_cache_hit": bool(result.timings.get("search_cache_hit")),
        "decision": decision,
        "recommended_offer_id": result.recommended_offer.offer_id if result.recommended_offer else None,
        "review_candidate_offer_id": result.review_candidate.offer.offer_id if result.review_candidate else None,
        "matched_attributes": list(match.matched_attributes) if match else [],
        "missing_attributes": list(match.missing_attributes) if match else [],
        "conflicting_attributes": list(match.conflicting_attributes) if match else [],
        "preferred_differences": preferred,
        "route": result.route.model_dump(mode="json") if result.route is not None else None,
        "provider_error_category": result.provider_error_category,
        "provider_call_suppressed": result.provider_call_suppressed,
    }


def _understanding_provenance_kind(
    understanding: ProductUnderstandingResult,
    cache_hit: bool,
    *,
    current_ai_mode: str,
) -> str:
    if cache_hit:
        return "cached_qwen" if understanding.mode == "qwen" else "cached_fallback"
    if understanding.mode == "qwen":
        return "fresh_qwen"
    if current_ai_mode == "qwen":
        return "fresh_fallback_after_qwen_failure"
    return "offline_deterministic_fallback"
