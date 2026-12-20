"""Rank comparable, source-backed 1C purchases independently of the card limit."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from functools import lru_cache
import re
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from averon_import.services.one_c_history.read_model import OneCHistoryCatalogSnapshot, OneCHistoryItem
from averon_import.services.sourcing.material_identity import (
    Concrete, canonical_name, concrete_identity, is_concrete, material_text, technical_markers,
)
from averon_import.services.sourcing.providers.one_c_history import confirmed_supplier_purchases

from .parser import parse_unit_basis
from .price_export import PriceOption, TenderPriceDecision


class AutomaticHistoryPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    count: StrictInt = Field(default=3, ge=1, le=5)
    order: Literal["cheapest", "expensive"] = "cheapest"
    unit: Literal["source", "т", "кг", "шт", "м", "м²", "м³", "л"] = "source"
    max_age_days: StrictInt | None = Field(default=None, ge=1, le=3650)


REASONS = {
    "UNTRUSTED_SOURCE": "Проверьте количество и единицу строки",
    "UNIT_MISMATCH": "Единица подбора несовместима со строкой",
    "INSUFFICIENT_IDENTITY": "Уточните марку, модель или артикул",
    "NO_MATCH": "Нет точного совпадения по материалу и характеристикам",
    "NO_UNIT": "Нет закупок в выбранной единице",
    "NO_PRICE": "Нет подтверждённой рублёвой цены с НДС",
    "TOO_OLD": "Закупки старше выбранного срока",
}


@dataclass(frozen=True, slots=True)
class _Identity:
    name: str
    model: str
    article: str
    manufacturer: str
    concrete: Concrete | None

    @classmethod
    def make(cls, name: str, model: str, article: str, manufacturer: str) -> _Identity:
        return cls(canonical_name(name), canonical_name(model), material_text(article),
                   material_text(manufacturer), concrete_identity(name, model))

    @property
    def key(self) -> tuple[str, str]:
        return ("concrete", self.concrete.grade) if self.concrete else ("name", self.name)

    def specific(self) -> bool:
        if not self.name or any(field.startswith("=") for field in (self.name, self.model, self.article, self.manufacturer)):
            return False
        if is_concrete(self.name):
            return self.concrete is not None
        if any(len(values) > 1 for values in technical_markers(f"{self.name} {self.model}").values()):
            return False
        return bool(self.model or self.article or self.manufacturer or re.search(r"\d", self.name)
                    or len(re.findall(r"[а-яa-z]{3,}", self.name)) >= 2)

    def accepts(self, other: _Identity) -> bool:
        if self.article and self.article != other.article:
            return False
        if self.manufacturer and self.manufacturer != other.manufacturer:
            return False
        if self.concrete:
            return other.concrete is not None and self.concrete.accepts(other.concrete)
        if self.model:
            return self.name == other.name and self.model == other.model
        # A separate, unrequested series or variant can change the product.
        return self.name == other.name and (not other.model or bool(self.article) or other.model == self.name)


def _identity(item: OneCHistoryItem) -> _Identity | None:
    # Events refer to a canonical item, not an individual descriptive variant.
    # A name change must not transfer a newer price to a different material.
    if not item.variants or any(not v.provenance_valid for v in item.variants):
        return None
    identities = {
        _Identity.make(v.item_name, v.characteristic or item.characteristic,
                       v.article or item.article, v.manufacturer or item.manufacturer)
        for v in item.variants
    }
    return identities.pop() if len(identities) == 1 else None


@lru_cache(maxsize=256)
def _basis(unit: str) -> tuple[str, int] | None:
    basis = parse_unit_basis(unit)
    if not basis["trusted"] or basis["dimension"] in {"package", "set"}:
        return None
    return basis["base_unit"], int(basis["scale"])


def _price(value: Decimal, source_scale: int, target_scale: int, quantity: Decimal):
    try:
        with localcontext() as context:
            context.prec = 50
            price = value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
            source_price = price * source_scale / target_scale
            total = (source_price * quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if price > 0 and price.adjusted() <= 8 and total.adjusted() <= 12:
                return price, source_price, total
    except InvalidOperation:
        pass
    return None


def select_history_prices(
    rows: list[dict[str, Any]], snapshot: OneCHistoryCatalogSnapshot,
    policy: AutomaticHistoryPolicy, progress: Callable[[int, int, str], None],
) -> list[TenderPriceDecision]:
    intents = [_Identity.make(row["name"], row["model"], row["article"], row["manufacturer"]) for row in rows]
    requested = {identity.key for identity in intents if identity.specific()}
    index = defaultdict(list)
    progress(0, len(rows), "Проверяем номенклатуру 1С")
    for item in snapshot.items:
        identity = _identity(item)
        if identity and identity.key in requested and identity.specific():
            index[identity.key].append((identity, item, confirmed_supplier_purchases(item)))
    today = datetime.now(timezone.utc).date()

    # Repeated materials share the comparison, never their row IDs or Excel formulas.
    @lru_cache(maxsize=500)
    def rank(intent: _Identity, source: tuple[str, int], target: tuple[str, int], quantity: Decimal):
        found = compatible = expired = False
        options = []
        for candidate, item, purchases in index.get(intent.key, ()):
            if not intent.accepts(candidate):
                continue
            found = True
            if any(_basis(v.raw_unit) != target for v in item.variants):
                continue
            compatible = True
            for event in purchases:
                if _basis(event.raw_unit) != target:
                    continue
                if policy.max_age_days and (today - date.fromisoformat(event.document_date)).days > policy.max_age_days:
                    expired = True
                    continue
                amounts = _price(event.effective_unit_price_gross, source[1], target[1], quantity)
                if amounts is None:
                    continue
                variant = item.variants[0]
                title = " · ".join(filter(None, (variant.item_name, variant.characteristic or item.characteristic,
                                                  variant.manufacturer or item.manufacturer)))
                options.append(PriceOption(
                    title, variant.article or item.article, event.counterparty, event.warehouse, event.document_date,
                    item.item_id, event.event_id, event.raw_unit, *amounts,
                ))
        if not options:
            if not found:
                return (), "NO_MATCH"
            if not compatible:
                return (), "NO_UNIT"
            return (), "TOO_OLD" if expired else "NO_PRICE"
        options.sort(key=lambda option: (
            option.price if policy.order == "cheapest" else -option.price,
            -date.fromisoformat(option.purchase_date).toordinal(), option.item_id, option.event_id,
        ))
        return tuple(options[:policy.count]), None

    def select(row: dict[str, Any], intent: _Identity) -> TenderPriceDecision:
        def blank(reason: str) -> TenderPriceDecision:
            return TenderPriceDecision(row["source_row_id"], row["excel_row"], False, reason,
                                       None, None, None, False, {"message": REASONS[reason]})

        source = _basis(row["raw_unit"])
        if not source or not row["quantity_trusted"] or row["unit_basis"] != parse_unit_basis(row["raw_unit"]):
            return blank("UNTRUSTED_SOURCE")
        target = source if policy.unit == "source" else _basis(policy.unit)
        if not target or target[0] != source[0]:
            return blank("UNIT_MISMATCH")
        if not intent.specific():
            return blank("INSUFFICIENT_IDENTITY")
        options, reason = rank(intent, source, target, Decimal(row["quantity"]))
        if reason:
            return blank(reason)
        best = options[0]
        return TenderPriceDecision(
            row["source_row_id"], row["excel_row"], True, None, best.source_price, best.total,
            "one_c_history", True, {"purchase_date": best.purchase_date}, options=options,
        )

    decisions = []
    for row, intent in zip(rows, intents, strict=True):
        decisions.append(select(row, intent))
        progress(len(decisions), len(rows), "Сравниваем цены закупок 1С")
    return decisions
