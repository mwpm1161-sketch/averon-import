"""Bounded decoding and product evidence for the offline web sourcing slice."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal
from urllib.parse import urlsplit
from xml.etree import ElementTree

from lxml.etree import ParserError
from lxml.html import HTMLParser, document_fromstring
from pydantic import BaseModel, ConfigDict

from averon_import.core.unit_normalization import normalize_unit_family
from averon_import.services.jobs import stable_fingerprint
from averon_import.services.sourcing.models import MatchDecision, MatchResult, Offer
from averon_import.services.sourcing.web_requirements import web_offer_attributes


WEB_PROVIDER = "internet"
MAX_PAGES = 20
MAX_BODY = 512 * 1024


class InvalidWebContent(ValueError):
    pass


def source_url(value: object) -> str:
    if not isinstance(value, str) or len(value) > 2048 or any(
        char.isspace() or ord(char) < 32 or char == "\\" for char in value
    ):
        return ""
    try:
        parts = urlsplit(value)
        if parts.scheme in {"http", "https"} and parts.hostname and not (
            parts.username is not None or parts.password is not None
        ):
            return value
    except ValueError:
        pass
    return ""


def search_urls(payload: bytes) -> list[str]:
    """Decode the XML inside a Search API response, in provider order."""
    try:
        if len(payload) > MAX_BODY:
            raise InvalidWebContent("XML is too large")
        text = payload.decode("utf-8-sig")
        if re.search(r"<!\s*(DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
            raise InvalidWebContent("XML declarations are unsupported")
        root = ElementTree.fromstring(text)
    except (UnicodeError, ElementTree.ParseError) as exc:
        raise InvalidWebContent("Malformed search response") from exc
    response = root.find("response")
    if root.tag != "yandexsearch" or response is None or response.find("error") is not None:
        raise InvalidWebContent("Unexpected search response")
    grouping = response.find("results/grouping")
    if grouping is None:
        raise InvalidWebContent("Search results are missing")
    docs = grouping.findall("group/doc")
    urls = [source_url(doc.findtext("url")) for doc in docs]
    if (len(grouping) and not docs) or not all(urls):
        raise InvalidWebContent("Search results contain no usable URLs")
    return list(dict.fromkeys(url for url in urls if url))[:MAX_PAGES]


class WebEvidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    locator: str
    value: str


class WebPrice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    amount: Decimal
    currency: str
    unit: str


class WebMatchDetails(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    matched_attributes: tuple[str, ...] = ()
    supporting_attributes: tuple[str, ...] = ()
    conflicting_attributes: tuple[str, ...] = ()
    missing_attributes: tuple[str, ...] = ()
    source_conflicts: tuple[str, ...] = ()
    explanation: str = ""

    @classmethod
    def from_match(cls, match: MatchResult, source_conflicts: tuple[str, ...]) -> WebMatchDetails:
        return cls(
            matched_attributes=tuple(match.matched_attributes),
            supporting_attributes=tuple(match.supporting_attributes),
            conflicting_attributes=tuple(match.conflicting_attributes),
            missing_attributes=tuple(match.missing_attributes),
            source_conflicts=source_conflicts,
            explanation=match.explanation,
        )


class WebTerms(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    amount: Decimal | None = None
    currency: str | None = None
    currency_verified: bool = False
    unit: str | None = None
    unit_verified: bool = False
    vat: Literal["unknown", "included", "excluded", "conflict"] = "unknown"


class WebCard(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    card_id: str
    card_version: str | None = None
    variant_id: str
    title: str
    seller: str
    article: str
    model: str = ""
    manufacturer: str = ""
    url: str
    retrieved_at: datetime
    price: WebPrice | None
    terms: WebTerms = WebTerms()
    attributes: dict[str, str]
    evidence: dict[str, WebEvidence]
    match: MatchDecision = MatchDecision.REVIEW
    match_details: WebMatchDetails | None = None

    def offer(self) -> Offer:
        """Identity projection only. Commercial selection must never use it."""
        attributes = web_offer_attributes(self.attributes)
        if self.model:
            attributes["model"] = self.model
        return Offer(
            offer_id=self.card_id,
            provider=WEB_PROVIDER,
            source_item_id=self.variant_id,
            title=self.title,
            article=self.article,
            manufacturer=self.manufacturer,
            price=None,
            price_unit="",
            url=self.url,
            attributes=attributes,
            retrieved_at=self.retrieved_at,
        )


_HIDDEN_HTML = {"script", "style", "template"}


def _excluded_html(node) -> bool:
    return not isinstance(node.tag, str) or node.tag in _HIDDEN_HTML or "hidden" in node.attrib


def _item_type(node) -> str:
    return node.get("itemtype", "").split("/")[-1]


def _microdata(node) -> dict:
    item: dict = {"@type": _item_type(node)}
    if node.get("itemid"):
        item["@id"] = node.get("itemid")

    def collect(parent) -> None:
        for child in parent:
            # Even a recovered or nested table row is a separate record.
            if _excluded_html(child) or child.tag == "tr":
                continue
            name = child.get("itemprop", "")
            if "itemscope" in child.attrib:
                if name and _item_type(child) not in {"Product", "ProductGroup"}:
                    item.setdefault(name, []).append(_microdata(child))
                continue
            if name:
                value = child.get("content") or child.get("value")
                if not value and not any(
                    _excluded_html(descendant) or "itemscope" in descendant.attrib or descendant.tag == "tr"
                    for descendant in child.iterdescendants()
                ):
                    value = child.text_content().strip()
                item.setdefault(name, []).append(value)
            else:
                collect(child)

    collect(node)
    return {
        key: value[0] if isinstance(value, list) and len(value) == 1 else value
        for key, value in item.items()
    }


def _objects(value: object) -> list[dict]:
    values = value if isinstance(value, list) else [value]
    return [item for item in values if isinstance(item, dict)]


def _scalar(value: object, limit: int = 300) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        return ""
    value = str(value).strip()
    return value if len(value) <= limit else ""


# Currencies recognized in this slice. Other labels remain visible as observations.
_CURRENCIES = frozenset("AED AMD AUD AZN BYN CAD CHF CNY EUR GBP GEL HKD INR JPY KRW KGS KZT RUB TRY UAH USD UZS".split())
_IDENTITY_KEYS = ("sku", "@id", "model", "mpn", "variant", "gtin", "brand", "manufacturer")
_CONDITIONAL_PRICE_FIELDS = {"minPrice", "maxPrice", "eligibleQuantity", "eligibleTransactionVolume", "validForMemberTier"}
_VAT_VALUES = {"true": "included", "1": "included", "false": "excluded", "0": "excluded"}


def _amount(raw: str) -> Decimal | None:
    if re.fullmatch(r"[0-9]{1,12}(?:[.,][0-9]{1,4})?", raw):
        amount = Decimal(raw.replace(",", "."))
        if amount > 0:
            return amount
    return None


def _commercial(offer: dict, base: str) -> tuple[WebTerms, WebPrice | None, dict[str, WebEvidence]]:
    specs = _objects(offer.get("priceSpecification"))
    sources = [(base, offer), *((f"{base}.priceSpecification[{i}]", spec) for i, spec in enumerate(specs))]
    evidence: dict[str, WebEvidence] = {}

    def observations(field: str) -> list[str]:
        values = []
        for index, (locator, item) in enumerate(sources):
            if field not in item:
                continue
            raw = item[field]
            observations_at_source = raw if isinstance(raw, list) else [raw]
            for position, observation in enumerate(observations_at_source):
                value = str(observation).lower() if isinstance(observation, bool) else _scalar(observation)
                values.append(value)
                if value:
                    key = field if field not in evidence else f"{field} [{index}.{position}]"
                    suffix = f"[{position}]" if isinstance(raw, list) else ""
                    evidence[key] = WebEvidence(locator=f"{locator}.{field}{suffix}", value=value)
        return values

    amounts = {_amount(value) for value in observations("price")}
    currencies = observations("priceCurrency")
    units = observations("unitText")
    vats = {_VAT_VALUES[value.casefold()] for value in observations("valueAddedTaxIncluded")
            if value.casefold() in _VAT_VALUES}

    currency_codes = {value.upper() for value in currencies}
    unit_families = {normalize_unit_family(value) for value in units}
    currency = currencies[0] if currencies and len(currency_codes) == 1 else None
    unit = units[0] if units and (len(set(units)) == 1 or len(unit_families) == 1 and None not in unit_families) else None
    terms = WebTerms(
        amount=next(iter(amounts)) if len(amounts) == 1 else None,
        currency=currency,
        currency_verified=bool(currency and currency.upper() in _CURRENCIES),
        unit=unit,
        unit_verified=bool(unit and normalize_unit_family(unit)),
        vat="conflict" if len(vats) > 1 else next(iter(vats), "unknown"),
    )
    conditional = any(_CONDITIONAL_PRICE_FIELDS.intersection(item) for _, item in sources)
    price = None
    if (terms.amount is not None and terms.currency_verified and terms.unit_verified
            and terms.vat != "conflict" and not conditional and len(specs) <= 1):
        assert currency and unit
        price = WebPrice(amount=terms.amount, currency=currency.upper(), unit=unit)
    return terms, price, evidence


def _identity(item: dict) -> dict[str, str]:
    identity = {}
    for key in _IDENTITY_KEYS:
        value = item.get(key)
        if isinstance(value, dict):
            value = value.get("@id") or value.get("name")
        text = _scalar(value, 2048)
        if text:
            identity[key] = text
    return identity


def _property_claims(item: dict):
    for index, attribute in enumerate(_objects(item.get("additionalProperty"))[:60]):
        name = _scalar(attribute.get("name"))
        raw_value = attribute.get("value")
        value = str(raw_value).lower() if isinstance(raw_value, bool) else _scalar(raw_value)
        if name and value:
            yield index, name, value


def _bound_offer(
    offer: dict, identity: dict[str, str], title: str, attributes: dict[str, str],
) -> bool:
    if offer.get("@type") != "Offer":
        return False
    markers = {key: value for key, value in _identity(offer).items() if key != "@id"}
    if "itemOffered" in offer:
        item = offer["itemOffered"]
        if not isinstance(item, dict):
            return False
        reference = _identity(item)
        if not reference or any(identity.get(key) != value for key, value in reference.items()):
            return False
        ref_title = _scalar(item.get("name"))
        if ref_title and ref_title.casefold() != title.casefold():
            return False
        present = web_offer_attributes(attributes)
        for _, name, value in _property_claims(item):
            ref = web_offer_attributes({name: value})
            if any(present.get(key) != wanted for key, wanted in ref.items()):
                return False
    return all(identity.get(key) == value for key, value in markers.items())


def _product_cards(product: dict, locator: str, url: str, observed: datetime) -> list[WebCard]:
    if product.get("@type") != "Product" or product.get("hasVariant"):
        return []
    title = _scalar(product.get("name"))
    if not title:
        return []
    identity = _identity(product)
    evidence = {"name": WebEvidence(locator=f"{locator}.name", value=title)}
    evidence.update({key: WebEvidence(locator=f"{locator}.{key}", value=value) for key, value in identity.items()})
    property_values: dict[str, set[str]] = {}
    for index, name, value in _property_claims(product):
        values = property_values.setdefault(name, set())
        if value in values:
            continue
        values.add(value)
        label = f"attribute:{name}" if len(values) == 1 else f"attribute:{name} [{index}]"
        evidence[label] = WebEvidence(locator=f"{locator}.additionalProperty[{index}]", value=value)
    attributes = {key: next(iter(values)) for key, values in property_values.items() if len(values) == 1}
    variant = stable_fingerprint([identity, title, {key: sorted(values) for key, values in property_values.items()}])

    result = []
    offers = [
        (index, offer) for index, offer in enumerate(_objects(product.get("offers"))[:MAX_PAGES])
        if _bound_offer(offer, identity, title, attributes)
    ]
    for index, offer in offers or [(0, {})]:
        base = f"{locator}.offers[{index}]"
        raw_seller = offer.get("seller")
        seller = _scalar(raw_seller.get("name")) if isinstance(raw_seller, dict) else ""
        seller_id = _scalar(raw_seller.get("@id"), 2048) if isinstance(raw_seller, dict) else ""
        item_evidence = dict(evidence)
        terms, price, numeric_evidence = _commercial(offer, base)
        item_evidence.update(numeric_evidence)
        if seller:
            item_evidence["seller"] = WebEvidence(locator=f"{base}.seller.name", value=seller)
        if seller_id:
            item_evidence["seller_id"] = WebEvidence(locator=f"{base}.seller.@id", value=seller_id)
        result.append(WebCard(
            card_id=stable_fingerprint([url, variant, seller_id, seller]),
            variant_id=variant,
            title=title,
            seller=seller,
            article=identity.get("sku", ""),
            model=identity.get("model", ""),
            manufacturer=identity.get("manufacturer", ""),
            url=url,
            retrieved_at=observed,
            attributes=attributes,
            evidence=item_evidence,
            terms=terms,
            price=price if seller and identity else None,
        ))
    return result


def _reconcile(first: WebCard, second: WebCard) -> WebCard:
    if first.price == second.price and first.terms == second.terms:
        return first
    left, right = first.terms, second.terms
    evidence = dict(first.evidence)
    for key, proof in second.evidence.items():
        old = evidence.get(key)
        if old is None:
            evidence[key] = proof
        elif old.value != proof.value:
            evidence[f"{key} ({proof.locator})"] = proof
    vats = {left.vat, right.vat} - {"unknown"}
    vat = "conflict" if len(vats) > 1 else next(iter(vats), "unknown")
    terms = WebTerms(
        amount=left.amount if left.amount == right.amount else None,
        currency=left.currency if left.currency == right.currency else None,
        currency_verified=left.currency == right.currency and left.currency_verified and right.currency_verified,
        unit=left.unit if left.unit == right.unit else None,
        unit_verified=left.unit == right.unit and left.unit_verified and right.unit_verified,
        vat=vat,
    )
    return first.model_copy(update={"price": None, "terms": terms, "evidence": evidence})


def _json_claims(pairs: list[tuple[str, object]]) -> dict[str, object]:
    record: dict[str, object] = {}
    for key, value in pairs:
        if key in record:
            prior = record[key]
            left = prior if isinstance(prior, list) else [prior]
            right = value if isinstance(value, list) else [value]
            record[key] = [*left, *right]
        else:
            record[key] = value
    return record


def page_cards(payload: bytes, url: str) -> list[WebCard]:
    if len(payload) > MAX_BODY or not source_url(url):
        raise InvalidWebContent("Invalid HTML source")
    try:
        # The HTML parser repairs omitted table end tags without fetching anything.
        page = document_fromstring(payload, parser=HTMLParser(encoding="utf-8", no_network=True))
    except ParserError:
        return []
    observed = datetime.now(timezone.utc)
    cards: dict[str, WebCard] = {}
    for index, node in enumerate(page.iter()):
        if any(_excluded_html(parent) for parent in node.iterancestors()):
            continue
        if node.tag == "script" and node.get("type", "").lower() == "application/ld+json" and "hidden" not in node.attrib:
            try:
                raw = json.loads(node.text or "", parse_float=Decimal, object_pairs_hook=_json_claims)
            except (ValueError, RecursionError):
                continue
            products = _objects(raw.get("@graph")) if isinstance(raw, dict) and "@graph" in raw else _objects(raw)
            source = f"JSON-LD[{index}]"
        elif not _excluded_html(node) and "itemscope" in node.attrib and _item_type(node) == "Product":
            products = [_microdata(node)]
            source = f"HTML[{index}]"
        else:
            continue
        for offset, product in enumerate(products):
            for card in _product_cards(product, f"{source}[{offset}]", url, observed):
                earlier = cards.get(card.card_id)
                cards[card.card_id] = card if earlier is None else _reconcile(earlier, card)
    return list(cards.values())[:MAX_PAGES]
