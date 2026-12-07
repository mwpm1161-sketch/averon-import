"""Offline-only composition for single-row internet sourcing."""
from __future__ import annotations

import os
import re
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from threading import RLock
from typing import Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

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


class OfflineWebTransport(Protocol):
    def search_xml(self, query: str) -> bytes: ...
    def page_html(self, url: str) -> bytes: ...


MAX_SEARCH_QUERIES = 4
_MAX_QUERY_LENGTH = 512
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
        or any(ord(char) < 32 or ord(char) == 127 for char in text)
    ):
        return ""
    return text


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


class StaleWebRun(ValueError):
    pass


class UnknownWebCard(ValueError):
    pass


class _OfflineWebAdapter:
    key = WEB_PROVIDER
    affinity = ProviderAffinity(adapter_revision="offline-xml-v2")

    def __init__(
        self, transport: OfflineWebTransport, public_name: str, queries: tuple[str, ...],
        publish: Callable[[WebCard], WebCard],
    ) -> None:
        self.transport = transport
        self.public_name = public_name
        self.queries = queries
        self.publish = publish

    def request_identity(
        self, intent: ProductIntent, *, limit: int, execution_scope_id: str,
    ) -> ProviderSearchRequestIdentity:
        return ProviderSearchRequestIdentity(
            execution_scope_id=execution_scope_id,
            provider_key=self.key,
            request_fingerprint=stable_fingerprint([
                self.public_name, self.queries, intent.fingerprint, limit,
            ]),
            affinity=self.affinity,
            limit=limit,
        )

    def execute_search(
        self, intent: ProductIntent, *, limit: int, request_counter: ProviderRequestCounter,
    ) -> ProviderSearchOutcome:
        card_limit = max(0, min(int(limit), MAX_PAGES))
        if card_limit == 0:
            return ProviderSearchOutcome(
                provider_key=self.key,
                state=ProviderSearchState.EMPTY,
                request_count=request_counter.request_count,
                affinity=self.affinity,
            )

        # All reads are supplied by the offline transport. The outbound counter remains zero.
        primary_queries = self.queries[:MAX_SEARCH_QUERIES]
        fallback_queries = _standalone_identity_queries(self.public_name, intent)
        combined_identity = _combined_identity_query(self.public_name, intent)
        primary_keys = [" ".join(query.casefold().split()) for query in primary_queries]
        combined_key = " ".join(combined_identity.casefold().split())
        fallback_rank = primary_keys.index(combined_key) if combined_key in primary_keys else 0

        query_results: list[list[str]] = []
        seen_result_urls: set[str] = set()
        attempted_queries: set[str] = set()
        failed = False

        def collect(query: str) -> bool:
            nonlocal failed
            key = " ".join(query.casefold().split())
            if key in attempted_queries or len(attempted_queries) >= MAX_SEARCH_QUERIES:
                return False
            attempted_queries.add(key)
            try:
                urls = search_urls(self.transport.search_xml(query))
            except (InvalidWebContent, OSError):
                failed = True
                urls = []
            novel = any(url not in seen_result_urls for url in urls)
            seen_result_urls.update(urls)
            query_results.append(urls)
            return novel

        for rank, query in enumerate(primary_queries):
            if len(attempted_queries) >= MAX_SEARCH_QUERIES:
                break
            novel = collect(query)
            if rank == fallback_rank and not novel:
                for fallback in fallback_queries:
                    if len(attempted_queries) >= MAX_SEARCH_QUERIES:
                        break
                    collect(fallback)

        urls = _interleave_unique_urls(query_results, limit=MAX_PAGES)
        page_card_sets: list[list[WebCard]] = []
        offers = []
        seen_cards: set[str] = set()

        def publish(card: WebCard) -> None:
            published = self.publish(card)
            offers.append(published.offer())
            seen_cards.add(card.card_id)

        for url in urls:
            try:
                cards = page_cards(self.transport.page_html(url), url)
            except (InvalidWebContent, OSError):
                failed = True
                continue
            page_card_sets.append(cards)
            # Publish one candidate per page as it arrives, so a later source
            # failure does not erase already available partial results.
            if len(offers) < card_limit:
                first_unique = next((card for card in cards if card.card_id not in seen_cards), None)
                if first_unique is not None:
                    publish(first_unique)
            if len(offers) >= card_limit:
                break

        # Fill unused slots from successfully loaded pages, even if another
        # source failed. Cycling keeps a full catalogue page from consuming them.
        if len(offers) < card_limit:
            for card in _interleave_unique_cards(page_card_sets, limit=card_limit):
                if card.card_id in seen_cards:
                    continue
                publish(card)
                if len(offers) >= card_limit:
                    break
        if failed:
            state = ProviderSearchState.PARTIAL_SUCCESS if offers else ProviderSearchState.FAILURE
        else:
            state = ProviderSearchState.SUCCESS if offers else ProviderSearchState.EMPTY
        return ProviderSearchOutcome(
            provider_key=self.key,
            state=state,
            offers=tuple(offers),
            request_count=request_counter.request_count,
            failure_category=ProviderFailureCategory.INVALID_RESPONSE if failed else None,
            affinity=self.affinity,
        )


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
    """Durable one-row snapshots over a bounded offline search transport."""

    def __init__(
        self, transport: OfflineWebTransport, write_json: Callable[[Path, object], None],
        *, offline_understanding: Callable[[dict, ProductIntent], ProductUnderstandingResult] | None = None,
    ) -> None:
        self.transport = transport
        self.write_json = write_json
        self.offline_understanding = offline_understanding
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
            if enabled():
                self._execute(
                    path, public_name, row_snapshot, queries, intent, source_conflicts, service,
                )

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
    ) -> None:
        with self.lock:
            run = self._read(path)
            self._save(path, run.model_copy(update={"status": "running"}))

        if self.offline_understanding is not None:
            try:
                understanding = self.offline_understanding(
                    deepcopy(row), intent.model_copy(deep=True),
                )
                if understanding.baseline_intent.source_row_id == intent.source_row_id:
                    # ProductUnderstanding proposals widen discovery only; matching keeps the baseline intent.
                    proposal = understanding.ai_proposal or understanding.resolved_intent
                    queries = plan_web_search_queries(
                        row, intent, proposed_queries=tuple(proposal.search_queries),
                    )
            except Exception:
                # Understanding is advisory; the deterministic search plan is always available.
                queries = plan_web_search_queries(row, intent)

        def publish(card: WebCard) -> WebCard:
            validator = WebTechnicalValidator(card.observation_conflicts, card.ambiguous_attributes)
            match = OfferMatcher(validator).match(intent, [card.offer()])[0]
            decision = match.decision
            if (source_conflicts or card.observation_conflicts) and decision != MatchDecision.REJECT:
                decision = MatchDecision.REVIEW
            card = card.model_copy(update={
                "match": decision,
                "match_details": WebMatchDetails.from_match(match, source_conflicts, card.observation_conflicts),
            })
            card = card.model_copy(update={"card_version": stable_fingerprint([
                run.run_id, run.revision, run.row_fingerprint, card.model_dump(mode="json"),
            ])})
            with self.lock:
                current = self._read(path)
                self._save(path, current.model_copy(update={"cards": (*current.cards, card)}))
            return card

        try:
            execution = service.execute_provider_selection(
                intent,
                selection=ProviderSelection(provider_keys=(WEB_PROVIDER,)),
                limit=MAX_PAGES,
                execution_scope=ProviderExecutionScope(execution_scope_id=run.run_id),
                provider_runner=ProviderRunner({
                    WEB_PROVIDER: _OfflineWebAdapter(self.transport, public_name, queries, publish),
                }),
            )
            outcome = execution.outcomes[0]
            success = outcome.state in {ProviderSearchState.SUCCESS, ProviderSearchState.EMPTY}
        except Exception:
            success = False

        with self.lock:
            current = self._read(path)
            if current.cards:
                status = "completed" if success else "partial"
            else:
                status = "empty" if success else "failed"
            reason = None if success else "source_error"
            self._save(path, current.model_copy(update={"status": status, "reason": reason}))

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
